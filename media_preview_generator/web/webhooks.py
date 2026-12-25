"""Webhook endpoints for Radarr/Sonarr/Custom integration.

Receives JSON POST payloads on media import, delays for the media server(s)
to finish indexing, debounces rapid imports, then triggers a job that
processes only the file path(s) from the payload(s) — no full-library scan.
"""

import base64
import json
import os
import re
import threading
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import wraps
from pathlib import Path
from typing import Any, TypedDict, cast

from flask import Blueprint, g, jsonify, request
from loguru import logger

from ..processing.retry_queue import retry_policy
from ..shutdown import is_shutting_down
from ..utils import sanitize_path
from .auth import api_token_required, tokens_match, validate_token
from .job_start import fail_unstarted_job
from .jobs import Job, JobStatus, get_job_manager, incoming_job_priority
from .settings_manager import get_settings_manager

webhooks_bp = Blueprint("webhooks_bp", __name__, url_prefix="/api/webhooks")

_MAX_WEBHOOK_DELAY_SECONDS = 3600

# Debounce timers and payload batches keyed by source and optional server id.
_pending_timers: dict[str, threading.Timer] = {}
_pending_batches: dict[str, dict[str, Any]] = {}
_pending_lock = threading.RLock()

# Recently dispatched (source, server_id, normalized_path, file_id) entries, used to drop duplicate webhook deliveries
# that arrive after the debounce batch has already fired: Plex in particular re-sends library.new events after metadata
# refreshes and analyzer reruns. ``file_id`` is the *arr's id of the imported file ("" for senders without one), so an
# upgrade written under the same name is a new file.
_recent_dispatches: dict[tuple[str, str, str, str], float] = {}
_RECENT_DISPATCH_TTL_SECONDS = 600
# Files Sonarr's per-file import events reported, keyed (source, server_id, downloadId, path), so its "Import
# Complete" event for the same download doesn't queue them again. Kept for hours: a slow season pack's first files
# are reported long before the event, well past _RECENT_DISPATCH_TTL_SECONDS.
_import_file_events: dict[tuple[str, str, str, str], float] = {}
_IMPORT_FILE_EVENT_TTL_SECONDS = 6 * 3600
# Default maximum batch age, extended to the longest accepted delay when explicitly longer. Without a cap a
# steady stream of imports held its batch until the stream stopped (342 files waited 55 minutes in one job).
_WEBHOOK_BATCH_MAX_WAIT_SECONDS = 600


def reset_webhook_debounce() -> None:
    """Test-only: cancel pending debounce Timers + wipe debounce state.

    Called by ``/api/__test/reset`` so a session-scoped Flask subprocess
    can be reused across e2e tests without one test's in-flight webhook
    state contaminating the next. The module-level state must go together:

    * ``_pending_timers`` — ``threading.Timer`` instances scheduled by
      ``_schedule_webhook_job``. If left running, a Timer scheduled by
      one test's webhook fires later inside the next test's JobManager.
    * ``_pending_batches`` — the payload-aggregation dict keyed by
      debounce source. Even if the Timer is cancelled, a surviving
      batch entry makes the next ``_schedule_webhook_job`` call for
      the same source ATTACH to the orphan batch instead of starting
      a fresh one — and that batch has no live Timer to fire it.
    * ``_recent_dispatches`` and ``_import_file_events`` — the dedup
      tables. Without clearing, a later test's webhook for the same
      file is dropped as a duplicate.

    All of it lives under ``_pending_lock``; cancel + clear atomically.
    Caller must already hold ``MPG_TEST_RESET=1`` gate.
    """
    with _pending_lock:
        for timer in _pending_timers.values():
            timer.cancel()
        _pending_timers.clear()
        _pending_batches.clear()
        _recent_dispatches.clear()
        _import_file_events.clear()


# In-memory log of received webhook events, persisted to disk on each write.
_HISTORY_MAX = 100
_webhook_history: deque = deque(maxlen=_HISTORY_MAX)
_history_lock = threading.Lock()
# Held from the snapshot to the end of the write, so an older snapshot can't land on top of a newer one. Separate from
# ``_history_lock`` so a slow disk doesn't block reading the history.
_history_save_lock = threading.Lock()


def _history_file_path() -> Path:
    """Resolve the persistent webhook history file inside the config directory."""
    config_dir = os.environ.get("CONFIG_DIR", "/config")
    return Path(config_dir) / "webhook_history.json"


def _load_history_from_disk() -> None:
    """Load webhook history from the persistent JSON file on startup.

    Silently no-ops if the file is missing or corrupt — the in-memory deque
    will simply start empty.
    """
    path = _history_file_path()
    if not path.exists():
        return
    try:
        with open(path) as f:
            entries = json.load(f)
        if isinstance(entries, list):
            with _history_lock:
                _webhook_history.clear()
                _webhook_history.extend(entries[-_HISTORY_MAX:])
            logger.debug("Loaded {} webhook history entries from {}", len(_webhook_history), path)
    except Exception as exc:
        logger.warning(
            "Couldn't load the saved webhook history from {} ({}: {}). "
            "Starting with an empty history: past webhook activity won't show up on the Webhook activity page, "
            "but new webhooks will still be received and recorded normally.",
            path,
            type(exc).__name__,
            exc,
        )


def _save_history_to_disk() -> None:
    """Persist the current webhook history deque to disk.

    Best-effort — failures are logged but never propagated.
    """
    try:
        from ..utils import atomic_json_save_with_backup

        with _history_save_lock:
            with _history_lock:
                snapshot = list(_webhook_history)
            atomic_json_save_with_backup(str(_history_file_path()), snapshot)
    except Exception as exc:
        logger.warning(
            "Couldn't save the webhook history to {} ({}: {}). Webhooks still work, but the Webhook activity page "
            "will lose recent entries after a restart. Check the config folder is writable and has free space.",
            _history_file_path(),
            type(exc).__name__,
            exc,
        )


def _authenticate_webhook(f):
    """Check X-Auth-Token, Authorization Bearer, Basic auth, or ``?token=`` query param.

    Collects candidate tokens from all sources and tries each against the
    webhook secret and app auth token.  ``X-Auth-Token`` is checked first
    because it is the dedicated webhook header; ``Authorization`` (Bearer /
    Basic) is a fallback.  This prevents browser-injected JWTs (e.g. from
    Tdarr's session) from shadowing the explicit webhook token.

    The ``?token=`` query parameter exists specifically for the native
    Plex webhook: Plex's webhook UI offers no place to add headers or
    HTTP Basic credentials, so the only way to authenticate a request
    coming from Plex Media Server is to embed the token in the URL
    that's registered with plex.tv.
    """

    @wraps(f)
    def decorated_function(*args: Any, **kwargs: Any) -> Any:
        candidates: list[tuple[str, str]] = []

        x_token = request.headers.get("X-Auth-Token", "").strip()
        if x_token:
            candidates.append(("X-Auth-Token", x_token))

        auth_header = request.headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            bearer = auth_header[7:].strip()
            if bearer:
                candidates.append(("Bearer", bearer))
        elif auth_header.startswith("Basic "):
            try:
                decoded = base64.b64decode(auth_header[6:].encode()).decode("utf-8", errors="replace")
                if ":" in decoded:
                    _, basic_pw = decoded.split(":", 1)
                    if basic_pw:
                        candidates.append(("Basic", basic_pw))
            except (ValueError, UnicodeDecodeError):
                logger.debug("Failed to decode Basic auth header")

        query_token = request.args.get("token", "").strip()
        if query_token:
            candidates.append(("query", query_token))

        if not candidates:
            logger.warning(
                "Webhook from {} rejected: no authentication token in the request (URL={}, method={}). "
                "Add the webhook secret as either an Authorization Bearer header, an X-Auth-Token header, "
                "or a ?token= query parameter. Plex's webhook UI doesn't allow headers, so use the "
                "?token= form for Plex.",
                request.remote_addr,
                request.path,
                request.method,
            )
            record_server_contact(kwargs.get("server_id"), "rejected", "no webhook secret was sent")
            return jsonify({"error": "Authentication required"}), 401

        settings = get_settings_manager()
        webhook_secret = settings.get("webhook_secret", "")

        # The inbound URL may carry ?server_id=<id> for routing (Plex Direct
        # registrations embed it so the dispatcher knows which configured
        # Plex sent the event). Auth itself uses only the global webhook
        # secret, then falls back to the API auth token.
        for _method, token in candidates:
            if webhook_secret and tokens_match(token, webhook_secret):
                return f(*args, **kwargs)
            if validate_token(token):
                return f(*args, **kwargs)

        logger.warning(
            "Webhook from {} rejected: token did not match (URL={}, supplied via {}). "
            "Other webhooks with the correct secret are still being accepted. "
            "Make sure the webhook secret your sender uses matches the one under Automation → Triggers → Settings. "
            "To rotate it, regenerate it there and update the sender.",
            request.remote_addr,
            request.path,
            candidates[0][0],
        )
        record_server_contact(kwargs.get("server_id"), "rejected", "the webhook secret didn't match")
        return jsonify({"error": "Authentication required"}), 401

    # Read by create_app's CSRF setup: a receiver checks its own secret and never reads the browser session, so it
    # needs no CSRF token (Radarr, Sonarr and Plex couldn't send one).
    decorated_function.is_webhook_receiver = True
    return decorated_function


class ServerLabels(TypedDict, total=False):
    """The server columns of a webhook history entry, and of the job it creates."""

    server_id: str | None
    server_name: str | None
    server_type: str | None


# Max basenames to store per history entry (matches job config cap for UI consistency)
_HISTORY_FILES_PREVIEW_CAP = 20


def _add_history_entry(
    source: str,
    event_type: str,
    title: str,
    status: str,
    *,
    job_id: str | None = None,
    path_count: int | None = None,
    files_preview: list[str] | None = None,
    server_id: str | None = None,
    server_name: str | None = None,
    server_type: str | None = None,
) -> None:
    """Append an event to the webhook history and persist to disk.

    Optional batch metadata (job_id, path_count, files_preview) is included
    for triggered debounced batches so the UI can show which files were in
    the batch. ``server_id`` / ``server_name`` / ``server_type`` capture the
    pinned destination for multi-server-aware history (the new ``?server_id=``
    query param on inbound webhook URLs).
    """
    entry: dict[str, object] = {
        "timestamp": datetime.now(UTC).isoformat(),
        "source": source,
        "event_type": event_type,
        "title": title,
        "status": status,
    }
    if job_id is not None:
        entry["job_id"] = job_id
    if path_count is not None:
        entry["path_count"] = path_count
    if files_preview is not None:
        entry["files_preview"] = files_preview[:_HISTORY_FILES_PREVIEW_CAP]
    if server_id:
        entry["server_id"] = server_id
    if server_name:
        entry["server_name"] = server_name
    if server_type:
        entry["server_type"] = server_type
    with _history_lock:
        _webhook_history.append(entry)
    _save_history_to_disk()


# The latest accepted and rejected request per configured server, so its Webhook card can show whether the webhook
# reaches us. In memory only: a rejected request proves nothing about the sender, so it must never cause disk writes.
_server_contact: dict[str, dict[str, dict[str, str]]] = {}
_server_contact_lock = threading.Lock()


def record_server_contact(server_id: str | None, outcome: str, detail: str) -> None:
    """Remember the latest request a server's per-server webhook URL received.

    Args:
        server_id: The id from the per-server URL. Ignored unless it names a configured server, so stray requests
            can't add entries.
        outcome: ``"accepted"`` or ``"rejected"``.
        detail: Short text for the UI: the event name, or why the request was rejected.
    """
    if not server_id:
        return
    servers = get_settings_manager().get("media_servers") or []
    if not any(isinstance(s, dict) and s.get("id") == server_id for s in servers):
        return
    with _server_contact_lock:
        _server_contact.setdefault(server_id, {})[outcome] = {
            # Milliseconds: JavaScript's Date.parse only promises to read three fractional digits.
            "at": datetime.now(UTC).isoformat(timespec="milliseconds"),
            "detail": detail[:120],
        }


def get_server_contact(server_id: str) -> dict[str, dict[str, str] | None]:
    """The latest accepted and rejected request for a server, each ``{"at", "detail"}`` or None."""
    with _server_contact_lock:
        entry = _server_contact.get(server_id, {})
        return {"accepted": entry.get("accepted"), "rejected": entry.get("rejected")}


# The only payload values written to the log: they name the event, never a person or a secret.
_LOGGED_PAYLOAD_KEYS = frozenset({"eventType", "event", "type"})


def _summarize_payload(data: dict, max_depth: int = 2) -> dict | str:
    """Return a shallow summary of a webhook payload for diagnostic logging.

    Keeps the key names and replaces each value with its type (and length), so the log shows the payload's structure
    without account names or anything a custom sender put in its body. The event names (``_LOGGED_PAYLOAD_KEYS``) are
    kept. Returns a string placeholder for non-dict inputs or when max_depth is exhausted.
    """
    if max_depth <= 0 or not isinstance(data, dict):
        return f"<{type(data).__name__}>"

    summary = {}
    for key, value in list(data.items())[:30]:
        if isinstance(value, dict):
            summary[key] = _summarize_payload(value, max_depth - 1)
        elif key in _LOGGED_PAYLOAD_KEYS and isinstance(value, str):
            summary[key] = value[:40]
        elif isinstance(value, list | str):
            summary[key] = f"<{type(value).__name__}[{len(value)}]>"
        else:
            summary[key] = f"<{type(value).__name__}>"
    return summary


def _debounce_key(source: str, server_id: str | None = None) -> str:
    """Build a stable debounce key — separate batches per (source, server_id)
    so a Radarr → Plex import never gets bundled with a Radarr → Emby import.
    """
    if server_id:
        return f"{source}::{server_id}"
    return source


def _resolve_webhook_server_context(server_id: str | None) -> tuple[str | None, str | None, str | None]:
    """Look up a configured server by id and return ``(id, name, type)``.

    Used by webhook handlers when the inbound URL carries ``?server_id=<id>``.
    Returns (None, None, None) when the id is missing or unknown — the job is
    then treated as "all owning servers" (legacy behaviour).
    """
    labels = _server_labels(server_id)
    if not labels and server_id:
        # Vendor sent a ServerId we don't recognise — could be a server the
        # user just deleted, or two installs sharing a UUID (Plex VM clone
        # is the usual culprit). Surface it so the operator can debug
        # instead of silently treating the webhook as unpinned.
        logger.warning(
            "Webhook server lookup: server {!r} is not configured, so this webhook goes to every server "
            "that owns the file. Check the server still exists on the Servers page, "
            "or use /api/webhooks/server/<id> to pick one.",
            server_id,
        )
    return labels.get("server_id"), labels.get("server_name"), labels.get("server_type")


def _server_labels(server_id: str | None) -> ServerLabels:
    """The server columns of a history entry or job for a configured server id; empty when it names none."""
    if not server_id:
        return {}
    raw = get_settings_manager().get("media_servers") or []
    if not isinstance(raw, list):
        return {}
    entry = next((e for e in raw if isinstance(e, dict) and e.get("id") == server_id), None)
    if entry is None:
        return {}
    return {
        "server_id": entry.get("id"),
        "server_name": entry.get("name") or entry.get("id"),
        "server_type": (entry.get("type") or "").lower() or None,
    }


def _url_server_labels() -> ServerLabels:
    """The history's server columns for the ``?server_id=`` of the request's webhook URL."""
    return _server_labels((request.args.get("server_id") or "").strip())


def _webhook_servers(path: str, pin: str | None) -> tuple[list, list[str]]:
    """The servers a webhook's file counts on (only the pinned one, when pinned) and the file's local path forms."""
    from ..servers.ownership import webhook_path_candidates
    from ..servers.registry import server_config_from_dict

    configs = []
    for entry in get_settings_manager().get("media_servers") or []:
        if isinstance(entry, dict):
            try:
                configs.append(server_config_from_dict(entry))
            except Exception:
                continue
    servers = [cfg for cfg in configs if cfg.id == pin] if pin else configs
    return servers, webhook_path_candidates(path, configs)


def _previews_wanted(path: str, pin: str | None) -> bool:
    """Whether a webhook's file gets a preview job: Previews is on for a library that holds it.

    Args:
        path: The file path the webhook reported.
        pin: The server the previews would publish to; None = every server.
    """
    from ..servers.ownership import find_owning_servers

    servers, candidates = _webhook_servers(path, pin)
    return any(find_owning_servers(candidate, servers) for candidate in candidates)


def _why_no_job(path: str, pin: str | None) -> str:
    """Why a webhook's file got no job at all: every feature is off for its library, or no library holds it."""
    from ..jobs.orchestrator import _build_path_mapping_mismatch_hints
    from ..servers.ownership import find_library_matches

    servers, candidates = _webhook_servers(path, pin)
    if any(find_library_matches(candidate, servers) for candidate in candidates):
        return "Previews, Intro & Credits and loudness are all off for its library"
    hint = _build_path_mapping_mismatch_hints([path], servers).get(path)
    return f"no library on your servers holds {path}" + (f". {hint}" if hint else "")


def _queue_webhook_jobs(
    source: str,
    paths: list[str],
    pin: str | None,
    delay: int,
    item_id_hints: dict[str, dict[str, str]] | None = None,
) -> list[str]:
    """Queue the webhook's Intro & Credits, loudness and voice activity jobs, each only where it is on for the files."""
    from ..markers.triggers import submit_webhook_jobs

    return submit_webhook_jobs(paths=paths, source=source, pin=pin, item_id_hints=item_id_hints, delay_s=delay)


def _as_dict(value: object) -> dict:
    """Return value if dict-like, otherwise an empty dict."""
    return value if isinstance(value, dict) else {}


def _check_and_record_dedup(source: str, server_id: str | None, canonical_path: str, file_id: str = "") -> int | None:
    """Return None if this dispatch is fresh (and record it); seconds-ago if dup.

    Shared by ``_schedule_webhook_job`` (Sonarr/Radarr/Custom debounced
    path) and ``create_vendor_webhook_job`` (Plex/Emby/Jellyfin immediate
    path) so both flows use the same dedup semantics:

    * Same ``(source, server_id, path, file_id)`` seen within ``_RECENT_DISPATCH_TTL_SECONDS``
      → return age in seconds (caller drops the webhook).
    * Else → record the entry under ``now`` and return None. A caller whose
      Job creation then fails must undo it with ``_forget_dispatch``, or the
      sender's retry would be dropped as a duplicate.
    * Expired entries are evicted opportunistically so the table stays
      bounded on long-running installs.

    Cross-source dispatches (Plex's ``library.new`` + Sonarr's import
    webhook for the same file) are *intentionally* allowed to create
    separate Jobs — they represent different events.

    Caller must hold ``_pending_lock``.
    """
    now_ts = datetime.now(UTC).timestamp()
    expired = [k for k, ts in _recent_dispatches.items() if now_ts - ts >= _RECENT_DISPATCH_TTL_SECONDS]
    for k in expired:
        _recent_dispatches.pop(k, None)
    dedup_key = (source, server_id or "", canonical_path, file_id)
    last = _recent_dispatches.get(dedup_key)
    if last is not None and (now_ts - last) < _RECENT_DISPATCH_TTL_SECONDS:
        return int(now_ts - last)
    _recent_dispatches[dedup_key] = now_ts
    return None


def _forget_dispatch(source: str, server_id: str | None, canonical_path: str, file_id: str = "") -> None:
    """Undo ``_check_and_record_dedup`` after a failed Job creation. Caller must hold ``_pending_lock``."""
    _recent_dispatches.pop((source, server_id or "", canonical_path, file_id), None)


def _was_recently_dispatched(source: str, server_id: str | None, canonical_path: str, file_id: str = "") -> bool:
    """Whether ``_check_and_record_dedup`` saw this ``(source, server_id, path, file_id)`` within the TTL, without recording it.

    Caller must hold ``_pending_lock``.
    """
    last = _recent_dispatches.get((source, server_id or "", canonical_path, file_id))
    return last is not None and datetime.now(UTC).timestamp() - last < _RECENT_DISPATCH_TTL_SECONDS


def _remember_import_file_event(source: str, server_id: str | None, download_id: str, path: str) -> None:
    """Record that a per-file import event of this download reported ``path`` (already normalised).

    Expired entries are evicted in the same pass. Caller must hold ``_pending_lock``.
    """
    now_ts = datetime.now(UTC).timestamp()
    expired = [k for k, ts in _import_file_events.items() if now_ts - ts >= _IMPORT_FILE_EVENT_TTL_SECONDS]
    for k in expired:
        _import_file_events.pop(k, None)
    _import_file_events[(source, server_id or "", download_id, path)] = now_ts


def _reported_by_import_file_event(source: str, server_id: str | None, download_id: str, path: str) -> bool:
    """Whether a per-file import event of this download reported ``path`` within the last few hours.

    Caller must hold ``_pending_lock``.
    """
    seen = _import_file_events.get((source, server_id or "", download_id, path))
    return seen is not None and datetime.now(UTC).timestamp() - seen < _IMPORT_FILE_EVENT_TTL_SECONDS


def create_vendor_webhook_job(
    source: str,
    canonical_path: str,
    item_id_by_server: dict[str, str] | None = None,
    *,
    server_id: str | None = None,
    server_id_filter: str | None = None,
    regenerate: bool = False,
    title: str | None = None,
    delay: int | None = None,
    deleted_paths: list[str] | None = None,
    extra_files: list[tuple[str, dict[str, str]]] | None = None,
    file_ids: dict[str, str] | None = None,
) -> str | None:
    """Create a Job for a webhook that arrived on the universal or per-server URL.

    This decides whether a delivery becomes a Job; when it does, the Job
    shows in the UI what fired, when, and what publisher outcomes resulted.
    The Job runner picks up
    the work and routes through the same orchestrator path Sonarr/Radarr
    webhooks use, but with a hint-aware short-circuit that skips Plex
    resolution (the vendor payload already named the item).

    De-duplicates against ``_recent_dispatches`` keyed by
    ``(source, server_id, path)``. Plex repeats ``library.new``
    after metadata refreshes — without dedup we'd spawn two-to-four
    identical jobs per imported file. Returns the new job's id, or
    ``None`` when every file was skipped as a recent duplicate.

    When Previews is off for every file's library, no preview job is made: the
    Intro & Credits, loudness and voice activity jobs are queued on their own,
    and the first of their ids is returned ("" when those are off too).

    Args:
        source: Sender identifier (``"plex"``, ``"emby"``, ``"jellyfin"``, ``"sonarr"``...).
            Surfaces in the Jobs UI as the "source" chip.
        canonical_path: Local-disk path the workers will operate on.
        item_id_by_server: Optional ``{server_id: item_id}`` hint that
            avoids reverse-lookups in the dispatcher when the vendor
            payload already named the item.
        server_id: Configured server id that owns this webhook (used to
            colour the source chip and label the Job's server column).
        server_id_filter: Pin publishers to this server only. Set when
            the request came in via ``/api/webhooks/server/<id>``.
        regenerate: Force a fresh extraction even if the .meta journal
            says the source is unchanged.
        title: Optional human-readable title (e.g. show + episode) for
            the Jobs UI. Falls back to the first file's basename.
        delay: Initial wait in seconds; defaults to the global webhook delay.
        deleted_paths: Files an upgrade replaced, whose previews the job cleans up.
        extra_files: Further ``(path, item_id_by_server)`` pairs for the same job, such as the other episodes of a
            show Plex announced as a whole.
        file_ids: The *arr's file id of each path that has one, so a replaced file of the same name is not dropped.
    """
    safe_source = str(source or "vendor").strip().lower() or "vendor"
    files: dict[str, dict[str, str]] = {}
    for raw_path, raw_hints in [(canonical_path, item_id_by_server), *(extra_files or [])]:
        path = _normalise_path(raw_path)
        if path:
            files.setdefault(path, {str(sid): str(item) for sid, item in (raw_hints or {}).items() if sid and item})
    if not files:
        return None

    b_sid, b_sname, b_stype = _resolve_webhook_server_context(server_id)
    server_labels: ServerLabels = {"server_id": b_sid, "server_name": b_sname, "server_type": b_stype}
    ids = file_ids or {}
    with _pending_lock:
        ages = {path: _check_and_record_dedup(safe_source, server_id, path, ids.get(path, "")) for path in files}
    for path, age_sec in ages.items():
        if age_sec is not None:
            logger.info(
                "Webhook from {}: dropping duplicate dispatch for '{}' (last seen {}s ago: Plex commonly "
                "repeats library.new after a metadata refresh; the first webhook already created the job).",
                safe_source,
                os.path.basename(path),
                age_sec,
            )
    fresh = [path for path, age_sec in ages.items() if age_sec is None]
    if not fresh:
        _add_history_entry(
            safe_source, "Webhook", title or os.path.basename(next(iter(files))), "deduped", **server_labels
        )
        return None

    try:
        # Where the previews would publish (``jobs.worker.resolve_per_item_pin``): the URL's pin, else an Emby or
        # Jellyfin sender alone, else every server.
        previews_pin = server_id_filter or (b_sid if b_stype not in (None, "plex") else None)
        wanted = [path for path in fresh if _previews_wanted(path, previews_pin)]
        first = (wanted or fresh)[0]
        basenames = [os.path.basename(path) for path in wanted or fresh]
        # Vendor-webhook callers (Plex/Emby/Jellyfin) don't always pass a payload-derived title, so fall back to a
        # basename-parsed clean title — keeps the Job-Queue Library column readable and consistent with
        # Sonarr/Radarr rows that already get "Show SxxEyy" / "Movie (Year)" from their structured payload.
        library_display = (title or "").strip() or _clean_title_from_basename(os.path.basename(first))

        settings = get_settings_manager()
        retry_count, retry_delay = retry_policy(settings)
        delay = _effective_webhook_delay(delay)
        hints = {path: files[path] for path in fresh if files[path]} or None

        if not wanted:
            queued = _queue_webhook_jobs(safe_source, fresh, server_id_filter, delay, hints)
            if not queued:
                # No job came of it, so a resend (after the settings are fixed, say) is looked at again.
                with _pending_lock:
                    for path in fresh:
                        _forget_dispatch(safe_source, server_id, path, ids.get(path, ""))
                logger.info(
                    "Webhook from {}: '{}' ignored: {}",
                    safe_source,
                    library_display,
                    _why_no_job(first, previews_pin),
                )
            _add_history_entry(
                safe_source,
                "Webhook",
                library_display,
                "queued" if queued else "ignored",
                job_id=queued[0] if queued else None,
                **server_labels,
            )
            return queued[0] if queued else ""

        overrides: dict[str, object] = {
            "sort_by": "newest",
            "webhook_paths": wanted,
            "webhook_retry_count": retry_count,
            "webhook_retry_delay": retry_delay,
            # Source pill (sonarr/radarr/sportarr/plex/emby/jellyfin/...)
            # MUST appear in overrides so the job runner's _apply_overrides
            # pass copies it onto Config.webhook_source — without that, the
            # worker hands None to process_canonical_path and any spawned
            # retry-chain row falls back to the raw filename + has no
            # source pill.
            "source": safe_source,
        }
        if hints:
            # {path: {server_id: item_id}} lets the orchestrator short-circuit Plex resolution and pass hints through.
            overrides["webhook_item_id_hints"] = hints
        if deleted_paths:
            overrides["webhook_deleted_paths"] = _dedupe_normalised_paths(deleted_paths)
        if server_id_filter:
            overrides["server_id"] = server_id_filter
        if regenerate:
            overrides["force_generate"] = True

        # Save the complete executable config before the job is visible to recovery.
        # These jobs retain their item hints and one-job-per-version response shape;
        # they do not join the path-only source batches used by dedicated routes.
        with _pending_lock:
            fire_at = datetime.now(UTC).timestamp() + delay
            job = get_job_manager().create_job(
                library_name=library_display,
                config={
                    **overrides,
                    "path_count": len(wanted),
                    "webhook_basenames": basenames[:_HISTORY_FILES_PREVIEW_CAP],
                    "webhook_debounce_pending": True,
                    "webhook_delay_mode": "vendor",
                    "webhook_fire_at": datetime.fromtimestamp(fire_at, tz=UTC).isoformat(),
                    "webhook_server_id": server_id,
                },
                priority=incoming_job_priority(),
                **server_labels,
            )
            ensure_pending_webhook(job.id)
    except Exception:
        with _pending_lock:
            for path in fresh:
                _forget_dispatch(safe_source, server_id, path, ids.get(path, ""))
        raise
    _queue_webhook_jobs(safe_source, fresh, server_id_filter, delay, hints)
    _add_history_entry(
        safe_source,
        "Webhook",
        title or basenames[0],
        "queued",
        job_id=job.id,
        path_count=len(wanted),
        files_preview=basenames,
        **server_labels,
    )
    logger.info(
        "Webhook from {}: created job {} for '{}'{}: processing in {}s",
        safe_source,
        job.id[:8],
        basenames[0] if len(wanted) == 1 else f"{len(wanted)} files of {library_display}",
        f" (pinned to {b_sname or server_id_filter})" if server_id_filter else "",
        delay,
    )
    return job.id


def _normalise_path(path: object) -> str:
    """A webhook's path with forward slashes and no ``.`` or ``..`` parts; "" when there's no usable path.

    Every path a webhook sends goes through here before ownership is checked, and the result is the path that is
    opened. Backslashes become slashes first, or ``..\\..`` from a Windows-style path would survive normalising.

    Args:
        path: The path as sent.
    """
    text = str(path or "").strip().replace("\\", "/")
    if not text or "\0" in text:
        return ""
    return sanitize_path(text).replace("\\", "/")


def _combine_path(base_path: str, relative_path: str) -> str:
    """Combine base and relative paths into a normalized absolute-ish path."""
    if not base_path or not relative_path:
        return ""
    return _normalise_path(os.path.join(base_path, relative_path))


def _entry_path(entry: object, folder: object) -> str:
    """The file a payload entry names: its ``path``, else its ``relativePath`` inside ``folder``; "" when neither."""
    entry = _as_dict(entry)
    absolute = str(entry.get("path") or "").strip()
    if absolute:
        return absolute
    return _combine_path(str(folder or "").strip(), str(entry.get("relativePath") or "").strip())


def _extract_radarr_file_path(payload: dict) -> str:
    """Extract a target file path from a Radarr Download webhook payload."""
    return _entry_path(payload.get("movieFile"), _as_dict(payload.get("movie")).get("folderPath"))


def _dedupe_normalised_paths(paths: list[str]) -> list[str]:
    """Normalise + dedupe a list of paths while preserving first-seen order."""
    seen: set[str] = set()
    out: list[str] = []
    for raw in paths:
        if not raw:
            continue
        normalised = _normalise_path(raw)
        if not normalised or normalised in seen:
            continue
        seen.add(normalised)
        out.append(normalised)
    return out


def _extract_radarr_deleted_paths(payload: dict) -> list[str]:
    """Extract paths of files Radarr replaced during a Download upgrade.

    On upgrade events Radarr's ``Download`` webhook carries a top-level
    ``deletedFiles`` array — each entry has ``path`` (absolute) or
    ``relativePath`` (combined with ``movie.folderPath``). Some forks
    additionally include ``movieFile.previousFile`` with the same shape.

    Returns a list of unique normalised absolute paths in stable order.
    Missing / malformed entries are silently skipped — webhook payloads
    from older versions and forks can omit fields without warning, and
    blowing up on those would lose the legitimate new-file processing
    that this Download event is *primarily* about.
    """
    folder_path = _as_dict(payload.get("movie")).get("folderPath")
    raw_deleted = payload.get("deletedFiles")
    entries = list(raw_deleted) if isinstance(raw_deleted, list) else []
    # Some Radarr forks (and the older v3 ``OnDownload`` template)
    # surface the replaced file under ``movieFile.previousFile`` instead.
    entries.append(_as_dict(payload.get("movieFile")).get("previousFile"))
    return _dedupe_normalised_paths([_entry_path(entry, folder_path) for entry in entries])


def _extract_sonarr_file_path(payload: dict) -> str:
    """Extract a target file path from a Sonarr/Sportarr Download webhook payload.

    Checks (in order):
    1. ``episodeFile.path``  (standard Sonarr)
    2. ``series.path`` + ``episodeFile.relativePath``  (Sonarr fallback)
    3. ``filePath``  (Sportarr flat payload)
    """
    path = _entry_path(payload.get("episodeFile"), _as_dict(payload.get("series")).get("path"))
    # Sportarr uses a flat filePath key at the root level
    return path or str(payload.get("filePath") or "").strip()


def _sonarr_file_list_paths(payload: dict, key: str) -> list[str]:
    """Paths of the episode files a Sonarr payload lists under ``key``.

    Each entry has ``path`` or ``relativePath`` (combined with ``series.path``). Returns unique normalised paths in
    stable order; malformed entries are silently skipped (see :func:`_extract_radarr_deleted_paths` for the rationale).
    """
    series_path = _as_dict(payload.get("series")).get("path")
    raw_files = payload.get(key)
    entries = raw_files if isinstance(raw_files, list) else []
    return _dedupe_normalised_paths([_entry_path(entry, series_path) for entry in entries])


def _extract_sonarr_deleted_paths(payload: dict) -> list[str]:
    """Extract paths of episode files Sonarr replaced during a Download upgrade.

    Sonarr's ``Download`` event carries the same ``deletedFiles`` array
    shape as Radarr — each entry has ``path`` or ``relativePath``
    (combined with ``series.path``).
    """
    return _sonarr_file_list_paths(payload, "deletedFiles")


def _extract_sonarr_import_complete_paths(payload: dict) -> list[str]:
    """Extract the file paths of Sonarr's "Import Complete" event.

    Sonarr v4 sends it once per import, right after the per-file ``Download`` events (one per episode file). It
    reuses ``eventType: "Download"`` but has no ``episodeFile``: every imported file is listed under
    ``episodeFiles[]`` instead, in the same shape as ``deletedFiles``.

    Returns:
        Unique normalised paths; empty when the payload has no usable ``episodeFiles``.
    """
    return _sonarr_file_list_paths(payload, "episodeFiles")


@dataclass(frozen=True)
class ArrEvent:
    """What a Radarr or Sonarr-compatible webhook says, however its URL goes on to schedule it.

    Attributes:
        event_type: The payload's ``eventType``.
        about_new_file: Whether the event announces an imported file; no other event queues anything.
        title: The movie, or the series plus episode codes ("Unknown" when the payload names neither).
        titled: Whether ``title`` came from the payload.
        paths: The imported files, normalised.
        deleted_paths: The files an upgrade replaced.
        file_ids: The *arr's file id of each imported path that has one.
        download_id: Sonarr's ``downloadId``, which ties an Import Complete to its per-file events.
        import_complete: Whether this is Sonarr's "Import Complete" summary of several files.
    """

    event_type: str
    about_new_file: bool
    title: str = "Unknown"
    titled: bool = False
    paths: list[str] = field(default_factory=list)
    deleted_paths: list[str] = field(default_factory=list)
    file_ids: dict[str, str] = field(default_factory=dict)
    download_id: str = ""
    import_complete: bool = False


def _file_ids(entries: list[tuple[str, object]]) -> dict[str, str]:
    """``{normalised path: file id}`` for the ``(path, payload entry)`` pairs whose entry has an ``id``."""
    return {
        normalised: str(file_id)
        for path, entry in entries
        if (normalised := _normalise_path(path)) and (file_id := _as_dict(entry).get("id"))
    }


def _read_radarr_event(data: dict) -> ArrEvent:
    """Read a Radarr webhook payload."""
    event_type = str(data.get("eventType", "")).strip()
    if event_type != "Download":
        return ArrEvent(event_type, about_new_file=False)
    title = str(_as_dict(data.get("movie")).get("title", "")).strip()
    return ArrEvent(
        event_type,
        about_new_file=True,
        title=title or "Unknown",
        titled=bool(title),
        paths=_dedupe_normalised_paths([_extract_radarr_file_path(data)]),
        deleted_paths=_extract_radarr_deleted_paths(data),
        file_ids=_file_ids([(_extract_radarr_file_path(data), data.get("movieFile"))]),
    )


def _read_sonarr_event(data: dict) -> ArrEvent:
    """Read a Sonarr or Sportarr webhook payload."""
    event_type = str(data.get("eventType", "")).strip()
    if event_type not in ("Download", "OnDownload"):
        return ArrEvent(event_type, about_new_file=False)
    # Sportarr uses eventTitle / instanceName instead of series.title
    series_title = next(
        (
            text
            for value in (_as_dict(data.get("series")).get("title"), data.get("eventTitle"), data.get("instanceName"))
            if (text := str(value or "").strip())
        ),
        "",
    )
    paths = _dedupe_normalised_paths([_extract_sonarr_file_path(data)])
    import_complete = False
    files = [(path, data.get("episodeFile")) for path in paths]
    if not paths:
        paths = _extract_sonarr_import_complete_paths(data)
        import_complete = bool(paths)
        series_path = _as_dict(data.get("series")).get("path")
        entries = data.get("episodeFiles")
        files = [(_entry_path(entry, series_path), entry) for entry in (entries if isinstance(entries, list) else [])]
    return ArrEvent(
        event_type,
        about_new_file=True,
        title=_format_sonarr_episode_title(series_title or "Unknown", data.get("episodes")),
        titled=bool(series_title),
        paths=paths,
        deleted_paths=_extract_sonarr_deleted_paths(data),
        file_ids=_file_ids(files),
        download_id=str(data.get("downloadId") or "").strip(),
        import_complete=import_complete,
    )


def _new_import_paths(source: str, server_id: str | None, event: ArrEvent) -> list[str]:
    """The files of a Sonarr event that still need a job.

    With "On File Import" on too, Sonarr sends one event per file and then the "Import Complete" summary. A summary's
    file is already covered when a per-file event of the same download got a job for it in the last few hours (a slow
    season pack reports its first files long before the summary), or when it was dispatched within the dedup window.

    Args:
        source: ``"sonarr"`` or ``"sportarr"``.
        server_id: The server the webhook URL names, if any.
        event: The event as read from the payload.

    Returns:
        The paths to schedule; for a per-file event, all of its paths.
    """
    if not event.import_complete:
        return event.paths
    with _pending_lock:
        return [
            path
            for path in event.paths
            if not _was_recently_dispatched(source, server_id, path, event.file_ids.get(path, ""))
            and not (event.download_id and _reported_by_import_file_event(source, server_id, event.download_id, path))
        ]


def _remember_queued_import_files(source: str, server_id: str | None, event: ArrEvent) -> None:
    """After a per-file import event was scheduled, note the files that have a job, for its Import Complete.

    A file that got no job (nothing to queue, or the job couldn't be created) is not in the dedup table and is left
    out, so the summary looks at it again.
    """
    if event.import_complete or not event.download_id:
        return
    with _pending_lock:
        for path in event.paths:
            if _was_recently_dispatched(source, server_id, path, event.file_ids.get(path, "")):
                _remember_import_file_event(source, server_id, event.download_id, path)


_EP_CODE_RE = re.compile(r"\b[Ss](\d{1,3})[Ee](\d{1,3})\b")
_YEAR_RE = re.compile(r"\((19|20)\d{2}\)")


def _clean_title_from_basename(basename: str) -> str:
    """Derive a Sonarr-style display title from a media filename.

    Producers like ``ShowName (Year) - SxxEyy - EpisodeName [tags].mkv``
    collapse to ``ShowName SxxEyy``. Movies of the form
    ``MovieName (Year) [tags].mkv`` collapse to ``MovieName (Year)``.
    Anything we don't recognise falls back to the basename minus its
    extension. Keeps the Job-Queue Library column compact and
    consistent across vendor webhooks (Plex / Emby / Jellyfin), which
    otherwise dump the raw filename next to a clean Sonarr-derived
    sibling row.
    """
    if not basename:
        return basename
    stem = basename.rsplit(".", 1)[0] if "." in basename else basename
    ep_match = _EP_CODE_RE.search(stem)
    if ep_match:
        # Drop "(YEAR)" before the SxxEyy, then take everything before
        # the SxxEyy as the show name. " - " separator is the common
        # Sonarr/Radarr layout but we tolerate plain spaces too.
        show = stem[: ep_match.start()].strip(" -._")
        show = _YEAR_RE.sub("", show).strip(" -._")
        season, episode = ep_match.group(1), ep_match.group(2)
        return f"{show} S{int(season):02d}E{int(episode):02d}".strip()
    # No SxxEyy → assume movie. Trim everything after the (YEAR).
    year_match = _YEAR_RE.search(stem)
    if year_match:
        return stem[: year_match.end()].strip(" -._")
    return stem


def _format_sonarr_episode_title(series_title: str, episodes: object) -> str:
    """Build display title for Sonarr episode(s): 'Show Name S01E05' or 'Show Name S01E05, S01E06'.

    Args:
        series_title: Series name from payload.
        episodes: List of episode dicts with seasonNumber/episodeNumber, or non-list for series only.

    Returns:
        Series title with SxxExx suffix when episode data is present.

    """
    if not series_title:
        series_title = "Unknown"
    episode_list = episodes if isinstance(episodes, list) and episodes else []
    if not episode_list:
        return series_title.strip()

    parts = []
    for ep in episode_list:
        ep_dict = _as_dict(ep)
        s = ep_dict.get("seasonNumber")
        e = ep_dict.get("episodeNumber")
        if s is not None and e is not None:
            try:
                parts.append(f"S{int(s):02d}E{int(e):02d}")
            except (TypeError, ValueError):
                pass
    if not parts:
        return series_title.strip()
    return f"{series_title.strip()} {', '.join(parts)}"


def _format_plex_title_from_metadata(metadata: dict) -> str | None:
    """Build a descriptive job title from a Plex webhook Metadata dict.

    Episodes return ``"Show - SxxExx - Episode Title"`` (or just
    ``"Show - SxxExx"`` when the episode title is blank or the generic
    ``"Episode N"`` placeholder Plex uses for shows without canonical titles).
    Movies return ``"Title (Year)"`` (or bare title if year is missing).
    Returns ``None`` when required fields are absent so the caller can fall
    back to a ratingKey lookup or the raw ``metadata.title``.
    """
    if not isinstance(metadata, dict):
        return None
    item_type = str(metadata.get("type", "")).strip().lower()

    if item_type == "episode":
        show = str(metadata.get("grandparentTitle", "")).strip()
        if not show:
            return None
        try:
            season_num = int(cast(Any, metadata.get("parentIndex")))
            episode_num = int(cast(Any, metadata.get("index")))
        except (TypeError, ValueError):
            return None
        season_episode = f"S{season_num:02d}E{episode_num:02d}"
        ep_title = str(metadata.get("title", "")).strip()
        tautology = f"episode {episode_num}"
        if not ep_title or ep_title.lower() == tautology:
            return f"{show} - {season_episode}"
        return f"{show} - {season_episode} - {ep_title}"

    if item_type == "movie":
        title = str(metadata.get("title", "")).strip()
        if not title:
            return None
        year = metadata.get("year")
        try:
            year_int = int(year) if year is not None else None
        except (TypeError, ValueError):
            year_int = None
        if year_int:
            return f"{title} ({year_int})"
        return title

    return None


def _format_plex_title_from_item(item) -> str | None:
    """Same format as :func:`_format_plex_title_from_metadata` but for a
    ``plexapi`` item object. Used when the webhook payload lacks structured
    fields and we have to fall back to a ratingKey lookup.
    """
    if item is None:
        return None
    synthetic: dict = {
        "type": getattr(item, "type", ""),
        "grandparentTitle": getattr(item, "grandparentTitle", ""),
        "parentIndex": getattr(item, "parentIndex", None),
        "index": getattr(item, "index", None),
        "title": getattr(item, "title", ""),
        "year": getattr(item, "year", None),
    }
    return _format_plex_title_from_metadata(synthetic)


def _validate_webhook_delay(handler: Callable) -> Callable:
    """Validate the optional URL override after authentication, including test events."""

    @wraps(handler)
    def decorated(*args: object, **kwargs: object) -> object:
        values = request.args.getlist("delay")
        g.webhook_delay = None
        if values:
            try:
                if len(values) != 1 or not re.fullmatch(r"[0-9]+", values[0]):
                    raise ValueError
                delay = int(values[0])
                if not 1 <= delay <= _MAX_WEBHOOK_DELAY_SECONDS:
                    raise ValueError
            except ValueError:
                return (
                    jsonify(
                        {
                            "success": False,
                            "error": f"delay must be a single integer from 1 to {_MAX_WEBHOOK_DELAY_SECONDS} seconds",
                        }
                    ),
                    400,
                )
            g.webhook_delay = delay
        return handler(*args, **kwargs)

    return decorated


def _webhook_job_kwargs(server_id: str | None) -> dict:
    kwargs = {"server_id": server_id} if server_id else {}
    delay = getattr(g, "webhook_delay", None)
    if delay is not None:
        kwargs["delay"] = delay
    return kwargs


def _effective_webhook_delay(delay: int | None) -> int:
    """Resolve the shared initial wait for every webhook ingestion route."""
    if delay is None:
        try:
            delay = int(get_settings_manager().get("webhook_delay", 60))
        except (TypeError, ValueError):
            delay = 60
    return max(1, min(_MAX_WEBHOOK_DELAY_SECONDS, delay))


def _arm_webhook_timer(key: str, batch: dict, delay: float | None = None) -> None:
    """Arm a wakeup bound to this exact batch revision; caller holds the pending lock."""
    old_timer = _pending_timers.pop(key, None)
    if old_timer is not None:
        old_timer.cancel()
    token = object()
    batch["timer_token"] = token
    if delay is None:
        delay = max(0, batch["fire_at"] - datetime.now(UTC).timestamp())
    timer = threading.Timer(delay, _execute_webhook_job, args=[key, token])
    timer.daemon = True
    _pending_timers[key] = timer
    timer.start()


def ensure_pending_webhook(job_id: str) -> bool:
    """Restore a waiting webhook job or batch instead of starting it early on resume.

    Returns:
        True when the job is owned by the debounce scheduler.
    """
    with _pending_lock:
        manager = get_job_manager()
        job = manager.get_job(job_id)
        if job is None or job.config.get("webhook_debounce_pending") is not True:
            return False
        if job.config.get("is_retry") or job.config.get("is_retry_chain"):
            return False
        if job.status != JobStatus.PENDING:
            return True
        source = job.config.get("source", "unknown")
        server_id = job.config.get("webhook_server_id")
        mode = job.config.get("webhook_delay_mode")
        key = f"vendor:{job.id}" if mode == "vendor" else _debounce_key(source, server_id)
        batch = _pending_batches.get(key)
        if batch is not None:
            if batch["job_id"] != job_id:
                logger.warning(
                    "Couldn't restore webhook job {}: its webhook group {} belongs to job {}",
                    job_id,
                    key,
                    batch["job_id"],
                )
            return True
        try:
            deadline = datetime.fromisoformat(job.config["webhook_fire_at"])
            if deadline.tzinfo is None:
                deadline = deadline.replace(tzinfo=UTC)
            fire_at = deadline.timestamp()
            opened_at = float(job.config.get("webhook_batch_opened_at", fire_at))
            max_wait = float(job.config.get("webhook_batch_max_wait", _WEBHOOK_BATCH_MAX_WAIT_SECONDS))
        except (KeyError, TypeError, ValueError):
            manager.complete_job(
                job_id, error="Couldn't restore this webhook job: its saved start time is invalid. Reprocess the job."
            )
            return True
        batch = {
            "mode": mode,
            "source": source,
            "server_id": server_id,
            "job_id": job_id,
            "file_paths": set(job.config.get("webhook_paths") or []),
            "deleted_paths": set(job.config.get("webhook_deleted_paths") or []),
            "titles": [job.library_name],
            "fire_at": fire_at,
            "opened_at": opened_at,
            "max_wait": max_wait,
            "server_id_pin": job.config.get("server_id"),
        }
        _pending_batches[key] = batch
        _arm_webhook_timer(key, batch)
        return True


def _schedule_webhook_job(
    source: str,
    title: str,
    file_path: str,
    server_id: str | None = None,
    *,
    deleted_paths: list[str] | None = None,
    early_scan: bool = True,
    delay: int | None = None,
    file_id: str = "",
) -> bool:
    """Schedule a debounced single-file webhook job and batch paths per (source, server_id).

    ``deleted_paths`` carries the Radarr/Sonarr ``deletedFiles[]`` array
    when this webhook is an upgrade event — they are merged into the
    batch and forwarded to ``process_canonical_path`` so the orphan
    cleanup / deleted-path nudge can fire. ``early_scan=False`` leaves the
    early scan-nudge to the caller (Sonarr's Import Complete sends one per
    folder, not one per file). ``file_id`` is the *arr's id of the file, when
    the payload has one.
    """
    safe_source = str(source or "unknown")
    safe_title = str(title or "Unknown")
    normalized_path = _normalise_path(file_path)
    if not normalized_path:
        logger.warning(
            "Webhook from {}: ignored {!r}: the payload didn't carry a file path. "
            "Other webhooks from this source are still being processed. "
            "If this keeps happening, check the sending tool's webhook template includes the file path "
            "(Radarr: 'movieFile.path' or 'movie.folderPath'+'movieFile.relativePath'; "
            "Sonarr: 'episodeFile.path', 'series.path'+'episodeFile.relativePath', or 'episodeFiles[].path').",
            safe_source,
            safe_title,
        )
        return False

    # Apply the same bound to settings and URL overrides so accepted delays
    # are never silently shortened by the scheduler.
    delay = _effective_webhook_delay(delay)
    debounce_key = _debounce_key(safe_source, server_id)
    basename = os.path.basename(normalized_path)
    b_sid, b_sname, b_stype = _resolve_webhook_server_context(server_id)

    if not _previews_wanted(normalized_path, b_sid):
        with _pending_lock:
            age_sec = _check_and_record_dedup(safe_source, server_id, normalized_path, file_id)
        if age_sec is not None:
            logger.info(
                "Webhook: {} duplicate of '{}' ignored (already dispatched {}s ago)", safe_source, safe_title, age_sec
            )
            _add_history_entry(safe_source, "Download", safe_title, "deduped", **_server_labels(b_sid))
            return False
        queued: list[str] = []
        try:
            queued = _queue_webhook_jobs(safe_source, [normalized_path], b_sid, delay)
        finally:
            if not queued:
                # No job came of it, so a resend (after the settings are fixed, say) is looked at again.
                with _pending_lock:
                    _forget_dispatch(safe_source, server_id, normalized_path, file_id)
        if queued:
            return True
        logger.info("Webhook from {}: '{}' ignored: {}", safe_source, safe_title, _why_no_job(normalized_path, b_sid))
        _add_history_entry(safe_source, "Download", safe_title, "ignored", **_server_labels(b_sid))
        return False

    # NOTE: _schedule_webhook_job uses _check_and_record_dedup ONLY as a
    # "have I already created a Job for this path very recently?" guard —
    # the entry is recorded immediately, but Sonarr's batching means
    # multiple paths from the same season-pack import will all be debounced
    # into one Job. The dedup catches the same delivery sent again within
    # the TTL; an upgrade has a new file id and gets its own job.
    #
    # Job-at-batch-open: a fresh batch creates the Job inside this lock so
    # the early scan-nudge that fires right after lock release can attach
    # its log lines to a real Job, not the global loguru sink. Subsequent
    # webhooks merging into the same batch use ``update_job_config`` /
    # ``update_job_library_name`` to refresh the displayed state.
    early_scan_job_id: str | None = None
    with _pending_lock:
        job_manager = get_job_manager()
        batch = _pending_batches.get(debounce_key)
        if batch is not None:
            pending_job = job_manager.get_job(batch["job_id"])
            if pending_job is None or pending_job.status in (
                JobStatus.CANCELLED,
                JobStatus.COMPLETED,
                JobStatus.FAILED,
                JobStatus.RUNNING,
            ):
                _pending_batches.pop(debounce_key)
                timer = _pending_timers.pop(debounce_key, None)
                if timer is not None:
                    timer.cancel()
        age_sec = _check_and_record_dedup(safe_source, server_id, normalized_path, file_id)
        dedup_skip = age_sec is not None

        if not dedup_skip:
            try:
                batch = _pending_batches.get(debounce_key)
                is_fresh_batch = batch is None

                # Computed up front so both the fresh-batch and merge paths
                # persist it on the Job, where the row's countdown reads it.
                now_ts = datetime.now(UTC).timestamp()
                opened_at = now_ts if batch is None else float(batch.get("opened_at", now_ts))
                elapsed = now_ts - opened_at
                max_wait = max(_WEBHOOK_BATCH_MAX_WAIT_SECONDS, delay, float(batch.get("max_wait", 0)) if batch else 0)
                wait_s = min(delay, max(0.0, max_wait - elapsed))
                fire_at_ts = now_ts + wait_s
                fire_at_iso = datetime.fromtimestamp(fire_at_ts, tz=UTC).isoformat()

                if is_fresh_batch:
                    job_manager = get_job_manager()
                    job = job_manager.create_job(
                        library_name=safe_title,
                        priority=incoming_job_priority(),
                        config={
                            "source": source,
                            "path_count": 1,
                            "webhook_basenames": [basename],
                            # webhook_paths must be saved when the batch opens: a restart
                            # during the debounce revives the job with this config, and
                            # without the paths it would run a full-library scan.
                            "webhook_paths": [normalized_path],
                            # ISO timestamp the debounce timer will fire at;
                            # the dashboard's job-row countdown reads this.
                            "webhook_fire_at": fire_at_iso,
                            # Like webhook_paths, persisted now so a job revived
                            # after a restart during the debounce keeps the publish
                            # pin the fire would have given it.
                            **({"server_id": b_sid} if b_sid else {}),
                            "webhook_debounce_pending": True,
                            "webhook_batch_opened_at": opened_at,
                            "webhook_batch_max_wait": max_wait,
                            "webhook_server_id": server_id,
                            "webhook_deleted_paths": sorted({p for p in (deleted_paths or []) if p}),
                        },
                        server_id=b_sid,
                        server_name=b_sname,
                        server_type=b_stype,
                    )
                    job_manager.add_log(
                        job.id,
                        f"INFO - Webhook accepted from {source}: {safe_title}: processing in ~{delay}s",
                    )
                    batch = {
                        "source": source,
                        "file_paths": set(),
                        "titles": [],
                        "server_id": server_id,
                        # The configured server the webhook named (None when unknown): the job's publish pin.
                        "server_id_pin": b_sid,
                        "deleted_paths": set(),
                        "job_id": job.id,
                        "opened_at": opened_at,
                        "max_wait": max_wait,
                    }
                    _pending_batches[debounce_key] = batch

                assert batch is not None
                batch["file_paths"].add(normalized_path)
                batch["titles"].append(safe_title)
                if deleted_paths:
                    for old in deleted_paths:
                        if old:
                            batch["deleted_paths"].add(old)

                path_count = len(batch["file_paths"])

                # On batch-merge, refresh the Job's config + library_name so
                # the UI reflects the growing batch. Skipped on the fresh-batch
                # path because ``create_job`` already set both correctly.
                if not is_fresh_batch:
                    job_manager = get_job_manager()
                    batch_paths_sorted = sorted(batch["file_paths"])
                    batch_basenames = [os.path.basename(p) for p in batch_paths_sorted]
                    job_manager.update_job_config(
                        batch["job_id"],
                        {
                            **cast(Job, job_manager.get_job(batch["job_id"])).config,
                            "source": source,
                            "path_count": path_count,
                            "webhook_basenames": batch_basenames[:_HISTORY_FILES_PREVIEW_CAP],
                            # Persist the full path list (no display-cap) so
                            # a restart-revival still finds every path the
                            # batch had accumulated. See the matching
                            # comment in the fresh-batch branch above.
                            "webhook_paths": batch_paths_sorted,
                            # Persist the new countdown before replacing the timer
                            # below so recovery and the job row share its deadline.
                            "webhook_fire_at": fire_at_iso,
                            # This call replaces the config: keep what batch-open
                            # persisted for a revival (see the fresh-batch branch).
                            **({"server_id": batch["server_id_pin"]} if batch.get("server_id_pin") else {}),
                            "webhook_debounce_pending": True,
                            "webhook_batch_opened_at": opened_at,
                            "webhook_batch_max_wait": max_wait,
                            "webhook_server_id": server_id,
                            "webhook_deleted_paths": sorted(batch["deleted_paths"]),
                        },
                    )
                    # Flip single-title → "N files" once the batch grows past 1.
                    if path_count > 1:
                        job_manager.update_job_library_name(
                            batch["job_id"],
                            f"{path_count} files",
                        )
                    job_manager.add_log(
                        batch["job_id"],
                        f"INFO - Webhook added to this job: {safe_title} (the job now has {path_count} file(s))",
                    )
                    if wait_s < delay:
                        job_manager.add_log(
                            batch["job_id"],
                            f"INFO - Job starts in {round(wait_s)}s: it waits at most "
                            f"{round(max_wait / 60)} minutes from its first webhook; "
                            "later webhooks start a new job",
                        )

                batch["fire_at"] = fire_at_ts
                batch["max_wait"] = max_wait

                _arm_webhook_timer(debounce_key, batch, wait_s)
                early_scan_job_id = batch["job_id"]
            except Exception:
                _forget_dispatch(safe_source, server_id, normalized_path, file_id)
                raise

    if dedup_skip:
        logger.info(
            "Webhook: {} duplicate of '{}' ignored (already dispatched {}s ago)", safe_source, safe_title, age_sec
        )
        _add_history_entry(safe_source, "Download", safe_title, "deduped", **_server_labels(b_sid))
        return False

    # Fire the early scan-nudge outside the debounce lock so a slow HTTP
    # call to the destination server can't block other inbound webhooks.
    # Per-path: every webhook that joins a batch gets its own scan-nudge
    # for *just its path* (idempotent and cheap; late-joining files in a
    # season-pack get their own head start).
    if early_scan and early_scan_job_id is not None:
        _kick_early_scan(normalized_path, b_sid, early_scan_job_id)
    _queue_webhook_jobs(safe_source, [normalized_path], b_sid, round(wait_s))

    logger.info(
        "Webhook: {} imported '{}': scheduling job with {} path(s) in {}s",
        safe_source,
        safe_title,
        path_count,
        round(wait_s),
    )
    return True


def _kick_early_scan(path: str, server_id_filter: str | None, job_id: str, *more_paths: str) -> None:
    """Fire a path-only ``trigger_refresh`` on each owning server.

    Runs on one daemon thread so the webhook handler returns immediately;
    log lines attach to ``job_id`` via :meth:`JobManager.add_log` so the
    operator sees the head-start activity inside the Job's own log.

    Best-effort: per-server exceptions are surfaced into the Job log and
    swallowed. The authoritative refresh still fires post-publish inside
    :func:`process_canonical_path` — this is purely a head-start that
    lets the server begin indexing during the file-stability delay
    window instead of waiting until processing begins.

    Args:
        path: A file to refresh for.
        server_id_filter: The only server to refresh, when the webhook is pinned to one.
        job_id: The job whose log gets the lines.
        more_paths: Further files of the same delivery, each in another folder.
    """

    def _run() -> None:
        job_manager = get_job_manager()
        try:
            from ..jobs.orchestrator import _resolve_webhook_path_to_canonical
            from ..servers.registry import ServerRegistry

            settings = get_settings_manager()
            media_servers = settings.get("media_servers") or []
            registry = ServerRegistry.from_settings(media_servers)
            configs = registry.configs()
            for webhook_path in (path, *more_paths):
                # Best-effort head-start: the authoritative dispatch pass logs the
                # path-mapping breadcrumb into the job log, so keep this resolution
                # silent to avoid a duplicate per-path line.
                canonical_path, matches = _resolve_webhook_path_to_canonical(
                    webhook_path, configs, log_resolution=False
                )
                if server_id_filter:
                    matches = [m for m in matches if m.server_id == server_id_filter]
                if not matches:
                    job_manager.add_log(
                        job_id,
                        f"INFO - Early library refresh: no configured server owns {webhook_path!r}, skipped",
                    )
                    continue
                for match in matches:
                    server = registry.get(match.server_id)
                    if server is None:
                        continue
                    try:
                        server.trigger_refresh(item_id=None, remote_path=canonical_path)
                        job_manager.add_log(
                            job_id,
                            f"INFO - Early library refresh sent to {server.name} for {canonical_path}",
                        )
                    except Exception as exc:
                        job_manager.add_log(
                            job_id,
                            f"WARNING - Early library refresh on {server.name} failed for {canonical_path}: {exc}",
                        )
                        logger.debug(
                            "Early scan-nudge failed on {} for {}: {}",
                            server.name,
                            canonical_path,
                            exc,
                        )
        except Exception as exc:
            logger.debug("Early-scan kickoff aborted for job {}: {}", job_id, exc)
            try:
                job_manager.add_log(job_id, f"WARNING - Early library refresh stopped by an error: {exc}")
            except Exception:
                pass

    threading.Thread(target=_run, daemon=True, name=f"early-scan-{job_id[:8]}").start()


def _execute_webhook_job(debounce_key: str, token: object | None = None) -> bool | None:
    """Claim the matching batch once; cancelled timer callbacks cannot claim its replacement.

    While the app is stopping nothing is dispatched: the job stays PENDING and the next start revives it.

    Returns:
        None when there was no batch to claim or its job no longer waits; else whether the job was started.
    """
    if is_shutting_down():
        return None
    with _pending_lock:
        batch = _pending_batches.get(debounce_key)
        if batch is None or (token is not None and batch.get("timer_token") is not token):
            return None
        if token is not None and batch["fire_at"] > datetime.now(UTC).timestamp():
            _arm_webhook_timer(debounce_key, batch)
            return None
        job = get_job_manager().get_job(cast(str, batch.get("job_id")))
        _pending_batches.pop(debounce_key)
        timer = _pending_timers.pop(debounce_key, None)
        if timer is not None:
            timer.cancel()
        if job is None or job.status in (JobStatus.CANCELLED, JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.RUNNING):
            return None
        # Keep release and async-start registration under the same lock as resume's
        # pending-state check. The starter re-enters this lock on the same thread.
        return _dispatch_webhook_batch(debounce_key, batch)


def _start_ready_webhook_job(job_id: str, config: dict) -> None:
    """Consume initial wait metadata before dispatch or a later paused-job resume."""
    from .routes import _start_job_async

    config = dict(config)
    for key in (
        "webhook_debounce_pending",
        "webhook_delay_mode",
        "webhook_fire_at",
        "webhook_server_id",
        "webhook_batch_opened_at",
        "webhook_batch_max_wait",
    ):
        config.pop(key, None)
    get_job_manager().update_job_config(job_id, config)
    # Do not create a paused worker that could absorb a concurrent resume call.
    if not get_settings_manager().processing_paused:
        _start_job_async(job_id, config)


def _dispatch_webhook_batch(debounce_key: str, batch: dict) -> bool:
    """Persist the complete executable job before handing the claimed batch to the runner.

    Returns:
        False when the job couldn't be started; it is then marked failed with the reason.
    """
    source = str(batch.get("source", "unknown"))
    batch_titles = batch.get("titles") or []

    try:
        if batch.get("mode") == "vendor":
            job = get_job_manager().get_job(batch["job_id"])
            if job is None:
                return False
            _start_ready_webhook_job(job.id, job.config)
            _add_history_entry(
                source,
                "Webhook",
                job.library_name,
                "triggered",
                job_id=job.id,
                path_count=job.config.get("path_count"),
                files_preview=job.config.get("webhook_basenames"),
                server_id=job.server_id,
                server_name=job.server_name,
                server_type=job.server_type,
            )
            return True
        webhook_paths = sorted(path for path in batch.get("file_paths", set()) if isinstance(path, str) and path)
        if not webhook_paths:
            logger.warning(
                "Webhook from {}: the webhooks waiting for this job had no valid file paths after removing duplicates, "
                "so the job is marked as failed. Other webhooks are still being processed. "
                "If you expected files here, the sender most likely posted blank or duplicate paths: "
                "check the recent webhook history on the Webhook activity page.",
                source,
            )
            get_job_manager().complete_job(
                batch["job_id"], error="Couldn't start this webhook job: the webhooks named no file."
            )
            _add_history_entry(source, "Download", "", "ignored_no_paths", job_id=batch["job_id"])
            return False

        basenames = [os.path.basename(p) for p in webhook_paths]
        first_title = batch_titles[0] if batch_titles else None
        # Drop the "Sonarr: " / "Radarr: " prefix — the source chip on the
        # job row carries that label now, so prepending it to library_name
        # is duplicate text.
        if len(webhook_paths) == 1 and first_title:
            library_display = first_title
        elif len(webhook_paths) == 1:
            library_display = basenames[0]
        else:
            library_display = f"{len(webhook_paths)} files"

        batch_server_id = batch.get("server_id")
        b_sid, b_sname, b_stype = _resolve_webhook_server_context(batch_server_id)

        job_manager = get_job_manager()
        job = job_manager.get_job(batch["job_id"])
        if job is None:
            return False
        job_manager.update_job_library_name(job.id, library_display)
        settings = get_settings_manager()
        retry_count, retry_delay = retry_policy(settings)

        # NOTE: dedup entries were already written by
        # ``_check_and_record_dedup`` inside ``_schedule_webhook_job`` at
        # debounce-schedule time. We deliberately do NOT refresh the
        # timestamps here — refreshing would extend the dedup window past
        # the configured TTL, blocking legitimate re-imports for up to
        # 2x TTL after the original fire.

        # ``deleted_paths`` carries Radarr/Sonarr ``deletedFiles[]`` from
        # upgrade events through to ``process_canonical_path`` so the
        # orphan cleanup pass + ``UpdateType:"Deleted"`` nudge can
        # target the precise paths the upgrade replaced.
        webhook_deleted_paths = sorted(
            path for path in batch.get("deleted_paths", set()) if isinstance(path, str) and path
        )

        overrides = {
            "sort_by": "newest",
            "webhook_paths": webhook_paths,
            "webhook_retry_count": retry_count,
            "webhook_retry_delay": retry_delay,
            # See create_vendor_webhook_job — source MUST live in
            # overrides so the job runner can plumb it onto Config.
            "source": source,
        }
        if b_sid:
            overrides["server_id"] = b_sid
        if webhook_deleted_paths:
            overrides["webhook_deleted_paths"] = webhook_deleted_paths
        config = {
            **job.config,
            **overrides,
            "path_count": len(webhook_paths),
            "webhook_basenames": basenames[:_HISTORY_FILES_PREVIEW_CAP],
        }
        _start_ready_webhook_job(job.id, config)
        _add_history_entry(
            source,
            "Download",
            first_title or source,
            "triggered",
            job_id=job.id,
            path_count=len(webhook_paths),
            files_preview=basenames,
            server_id=b_sid,
            server_name=b_sname,
            server_type=b_stype,
        )
        return True
    except Exception as exc:
        title_label = batch_titles[0] if batch_titles else source
        logger.exception(
            "Webhook from {}: could not start the processing job for {!r} due to an unexpected error. "
            "Other webhooks are still being accepted. The job is marked as failed; reprocess it. "
            "See the traceback below for the underlying cause; if it repeats, please open a GitHub issue "
            "with the recent log lines.",
            source,
            title_label,
        )
        fail_unstarted_job(batch["job_id"], exc)
        _add_history_entry(source, "Download", title_label, "error", job_id=batch["job_id"])
        return False


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


def _ignore_no_path_response(source: str, label: str, title: str, data: dict):
    """Record and answer a Radarr/Sonarr "Download" payload that carried no file path."""
    logger.debug("Webhook: {} payload had no extractable file path. Structure: {}", label, _summarize_payload(data))
    _add_history_entry(source, "Download", title, "ignored_no_path", **_url_server_labels())
    return (
        jsonify({"success": True, "message": f"Ignored '{title}' download: no file path in payload"}),
        200,
    )


def _open_delivery(source: str, label: str, advice: str, *, unnamed_event: str = ""):
    """Read a dedicated URL's JSON body and answer what never queues anything: a bad body, a Test, the master switch.

    Args:
        source: Identifier for the history (``"radarr"``, ``"sonarr"``, ``"custom"``...).
        label: The sender's name in messages.
        advice: What to check in the sender when the body can't be read.
        unnamed_event: The history's event type for a payload that names none.

    Returns:
        ``(data, event_type, response)``: ``response`` is the answer to return as it is, else None.
    """
    data = request.get_json(force=True, silent=True)
    if not data or not isinstance(data, dict):
        logger.warning(
            "Webhook from {}: {} request ignored: the body wasn't valid JSON (Content-Type={}, Content-Length={}). "
            "Other webhooks are still being accepted. {}",
            request.remote_addr,
            label,
            request.content_type,
            request.content_length,
            advice,
        )
        return {}, "", (jsonify({"success": False, "error": "Invalid or missing JSON body"}), 400)

    event_type = str(data.get("eventType", "")).strip()
    if event_type == "Test":
        _add_history_entry(source, "Test", "", "test", **_url_server_labels())
        return data, event_type, jsonify({"success": True, "message": f"{label} webhook configured successfully"})

    if not get_settings_manager().get("webhook_enabled", True):
        _add_history_entry(source, event_type or unnamed_event, "", "disabled", **_url_server_labels())
        logger.info("Webhook: {} event '{}' ignored (webhooks disabled)", label, event_type)
        return data, event_type, jsonify({"success": True, "message": "Webhooks disabled"})

    return data, event_type, None


def _ignore_event_response(source: str, label: str, event_type: str):
    """Record and answer a Radarr/Sonarr event that announces no imported file."""
    _add_history_entry(source, event_type, "", "ignored", **_url_server_labels())
    logger.info("Webhook: {} event '{}' ignored", label, event_type)
    return jsonify({"success": True, "message": f"Ignored event: {event_type}"})


def _not_queued_response(title: str):
    """Answer a webhook that queued nothing: a recent duplicate, or no job to make (history says which, the log why)."""
    message = f"No job created for '{title}': a recent webhook already started one, or no feature is on for its library. See the webhook history."
    return jsonify({"success": True, "message": message}), 200


def _schedule_webhook_files(
    source: str, title: str, paths: list[str], server_id: str | None, file_ids: dict[str, str] | None = None
) -> list[str]:
    """Schedule each of one delivery's files, then send one early library refresh per folder.

    A server scans a folder at a time, so a long file list needs no refresh per file.

    Returns:
        The paths that got a job.
    """
    kwargs = _webhook_job_kwargs(server_id)
    ids = file_ids or {}
    queued: list[str] = []
    for path in paths:
        options: dict[str, Any] = {**kwargs, "file_id": ids[path]} if path in ids else kwargs
        if _schedule_webhook_job(source, title, path, early_scan=False, **options):
            queued.append(path)
    if queued:
        _nudge_once_per_folder(queued, source, server_id)
    return queued


def _nudge_once_per_folder(queued_paths: list[str], source: str, server_id: str | None) -> None:
    """Send one early scan-nudge per folder for the paths just batched (a server scans a folder at a time)."""
    with _pending_lock:
        batch = _pending_batches.get(_debounce_key(source, server_id))
        if batch is None:
            return
        job_id = batch["job_id"]
        pin = batch.get("server_id_pin")
        # A file whose library has previews off is queued without joining the batch: nothing to nudge for it.
        batched = [p for p in map(_normalise_path, queued_paths) if p in batch["file_paths"]]
    first_per_folder = {os.path.dirname(path): path for path in reversed(batched)}
    if first_per_folder:
        first, *others = sorted(first_per_folder.values())
        _kick_early_scan(first, pin, job_id, *others)


@webhooks_bp.route("/radarr", methods=["POST"])
@_authenticate_webhook
@_validate_webhook_delay
def radarr_webhook():
    """Receive Radarr webhook payloads."""
    data, event_type, response = _open_delivery(
        "radarr",
        "Radarr",
        "Make sure Radarr is configured to send JSON (Settings → Connect → your webhook → Method = POST). "
        "If you've added a custom proxy, check it isn't transforming the body.",
    )
    if response is not None:
        return response

    event = _read_radarr_event(data)
    if not event.about_new_file:
        return _ignore_event_response("radarr", "Radarr", event_type)

    movie_file_path = next(iter(event.paths), "")

    server_id = (request.args.get("server_id") or "").strip() or None
    kwargs = _webhook_job_kwargs(server_id)
    if movie_file_path in event.file_ids:
        kwargs["file_id"] = event.file_ids[movie_file_path]
    if event.deleted_paths:
        kwargs["deleted_paths"] = event.deleted_paths
    if not _schedule_webhook_job("radarr", event.title, movie_file_path, **kwargs):
        if not movie_file_path:
            return _ignore_no_path_response("radarr", "Radarr", event.title, data)
        return _not_queued_response(event.title)

    _add_history_entry("radarr", "Download", event.title, "queued", **_url_server_labels())

    return (
        jsonify({"success": True, "message": f"Job created for '{event.title}'"}),
        202,
    )


def _handle_sonarr_compatible_webhook(source: str):
    """Shared handler for Sonarr-compatible webhook payloads (Sonarr, Sportarr).

    Args:
        source: Identifier for history/debounce (e.g. ``"sonarr"``, ``"sportarr"``).

    Returns:
        Flask response tuple.
    """
    label = source.title()
    data, event_type, response = _open_delivery(
        source,
        label,
        f"Check the {label} Connect webhook is configured for POST with JSON body; if you've added a proxy in front, "
        "confirm it isn't transforming the body.",
    )
    if response is not None:
        return response

    event = _read_sonarr_event(data)
    if not event.about_new_file:
        return _ignore_event_response(source, label, event_type)

    server_id = (request.args.get("server_id") or "").strip() or None
    paths = _new_import_paths(source, server_id, event)
    if event.import_complete:
        return _handle_sonarr_import_complete(source, event, paths, server_id)
    episode_file_path = next(iter(paths), "")
    kwargs = _webhook_job_kwargs(server_id)
    if episode_file_path in event.file_ids:
        kwargs["file_id"] = event.file_ids[episode_file_path]
    if event.deleted_paths:
        kwargs["deleted_paths"] = event.deleted_paths
    scheduled = _schedule_webhook_job(source, event.title, episode_file_path, **kwargs)
    _remember_queued_import_files(source, server_id, event)
    if not scheduled:
        if not episode_file_path:
            return _ignore_no_path_response(source, label, event.title, data)
        return _not_queued_response(event.title)

    _add_history_entry(source, "Download", event.title, "queued", **_url_server_labels())

    return (
        jsonify({"success": True, "message": f"Job created for '{event.title}'"}),
        202,
    )


def _handle_sonarr_import_complete(source: str, event: ArrEvent, fresh: list[str], server_id: str | None):
    """Queue the files of a Sonarr "Import Complete" event that no per-file event queued already.

    Sonarr's per-file events queue every file when they're on, so the summary is then dropped quietly
    (:func:`_new_import_paths`). With only "On Import Complete" on, its files are queued here, through the same
    ``_schedule_webhook_job`` normalisation and dedup as a per-file event, with one early scan-nudge per folder.

    Args:
        source: ``"sonarr"`` or ``"sportarr"``.
        event: The event as read from the payload.
        fresh: The event's paths that no per-file event reported.
        server_id: The ``?server_id=`` the webhook URL carries, if any.

    Returns:
        Flask response tuple.
    """
    queued = _schedule_webhook_files(source, event.title, fresh, server_id, event.file_ids)
    if not queued:
        logger.debug(
            "Webhook from {}: import-complete event for {!r} ignored: its {} file(s) were already queued by their "
            "own import events",
            source,
            event.title,
            len(event.paths),
        )
        return jsonify({"success": True, "message": f"'{event.title}': every file already has a job"}), 200

    _add_history_entry(source, "Download", event.title, "queued", **_url_server_labels())
    return (
        jsonify({"success": True, "message": f"Job created for '{event.title}' ({len(queued)} file(s))"}),
        202,
    )


@webhooks_bp.route("/sonarr", methods=["POST"])
@_authenticate_webhook
@_validate_webhook_delay
def sonarr_webhook():
    """Receive Sonarr webhook payloads."""
    return _handle_sonarr_compatible_webhook("sonarr")


@webhooks_bp.route("/sportarr", methods=["POST"])
@_authenticate_webhook
@_validate_webhook_delay
def sportarr_webhook():
    """Receive Sportarr webhook payloads (Sonarr-compatible format)."""
    return _handle_sonarr_compatible_webhook("sportarr")


def _plex_payload_field(req) -> str | None:
    """The ``payload`` part of a Plex webhook's multipart body, or None when there is none.

    Plex sends the JSON as a form field, followed for some events by a JPEG thumbnail. Whether it arrives as a form
    field or as a file part depends on the client or proxy in front of Plex, so both are read.

    Raises:
        OSError: The file part couldn't be read.
    """
    if req.form and (raw := req.form.get("payload")) is not None:
        return raw
    file_part = req.files.get("payload") if req.files else None
    return None if file_part is None else file_part.read().decode("utf-8", errors="replace")


def _extract_plex_payload(req) -> tuple[dict | None, str | None]:
    """Extract the JSON payload from a Plex webhook request.

    As a convenience for tests and curl-based debugging a raw JSON body is accepted too; Plex itself never sends one.
    """
    try:
        raw = _plex_payload_field(req)
    except OSError as exc:
        return None, f"could not read payload part: {exc}"

    if raw is None:
        try:
            data = req.get_json(force=True, silent=True)
        except Exception:
            data = None
        if isinstance(data, dict):
            return data, None
        return None, "missing 'payload' field"

    try:
        data = json.loads(raw)
    except (TypeError, ValueError) as exc:
        return None, f"invalid JSON in payload: {exc}"
    if not isinstance(data, dict):
        return None, "payload must be a JSON object"
    return data, None


def _resolve_plex_paths_from_rating_key(
    rating_key: int | str,
    *,
    server_id: str | None = None,
) -> tuple[list[str], str | None]:
    """:func:`_resolve_plex_files_from_rating_key` as file paths only."""
    files, display_title = _resolve_plex_files_from_rating_key(rating_key, server_id=server_id)
    return [file_path for _rating_key, file_path in files], display_title


def _resolve_plex_files_from_rating_key(
    rating_key: int | str,
    *,
    server_id: str | None = None,
) -> tuple[list[tuple[str, str]], str | None]:
    """Look up a Plex item by ratingKey and return ``(ratingKey, file)`` for
    every file under it, and a formatted display title.

    Plex's ``library.new`` payload identifies items by ratingKey but
    does not consistently include file paths in the Metadata block.
    This helper instantiates a PlexServer using the configured token,
    walks ``item.media[*].parts[*].file`` to recover the paths, and
    derives a descriptive title from the same fetched item so callers
    don't need a second Plex round trip.

    Args:
        rating_key: The Plex ``ratingKey`` from the webhook Metadata.
        server_id: Optional ``media_servers[].id`` pinning the lookup to
            a specific Plex install. Required for multi-Plex installs —
            without it the lookup projects from ``media_servers[0]`` and
            misses every ratingKey owned only by the second (or later)
            Plex.

    Returns ``([], None)`` on any failure (item not found, Plex
    unreachable, no media parts).
    """
    from ..config import derive_legacy_plex_view, load_config
    from ..plex_client import plex_server, retry_plex_call

    try:
        # log_validation_errors=False — the warning below is the
        # user-facing message; the ❌ Configuration Error preamble
        # would just duplicate it on every Plex webhook fire.
        config = load_config(log_validation_errors=False)
    except Exception as exc:
        logger.warning(
            "Plex webhook lookup: could not load this app's saved settings ({}: {}). "
            "The incoming Plex webhook for this item is being ignored: open the Settings page and "
            "confirm it saves cleanly, then try again.",
            type(exc).__name__,
            exc,
        )
        return [], None

    # Multi-Plex routing: when the caller knows which Plex sent the
    # webhook (matched the payload's Server.uuid against
    # server_identity), project that Plex's connection settings onto
    # ``config`` so the plex_server() call connects to the right server.
    # Without this, ``load_config`` returns the legacy view derived
    # from media_servers[0], and a Plex-B-only ratingKey lookup
    # silently fails with "ratingKey not recognised".
    try:
        raw_servers = get_settings_manager().get("media_servers") or []
        plex_view = derive_legacy_plex_view(raw_servers, server_id=server_id)
        for key in ("plex_url", "plex_token", "plex_verify_ssl", "plex_timeout"):
            if key in plex_view:
                setattr(config, key, plex_view[key])
    except Exception as exc:
        logger.debug(
            "Plex webhook lookup: per-server view projection failed ({}). "
            "Falling back to load_config()'s default Plex.",
            exc,
        )

    try:
        plex = plex_server(config)
    except Exception as exc:
        logger.warning(
            "Plex webhook lookup: could not connect to Plex to look up the item ({}: {}). "
            "The incoming webhook for this item is being skipped this time. "
            "Verify the Plex URL/token in Settings and that Plex is reachable from this app.",
            type(exc).__name__,
            exc,
        )
        return [], None

    try:
        item = retry_plex_call(plex.fetchItem, int(rating_key))
    except Exception as exc:
        logger.warning(
            "Plex webhook lookup: Plex returned an error when asked for item ratingKey={} ({}: {}). "
            "This webhook is being skipped: Plex itself is reachable, but doesn't recognise that "
            "ratingKey. The item may still be analyzing; another library.new event should fire when "
            "Plex finishes. If it doesn't, trigger 'Refresh Metadata' on the item.",
            rating_key,
            type(exc).__name__,
            exc,
        )
        return [], None

    # When Plex's library.new fires for a Show or Season
    # (which happens whenever a whole series or season is added at
    # once, not just per-episode), the item itself has no media/parts
    # — those live on the child Episodes. Walk down to the leaf items
    # so the webhook actually finds files for TV instead of silently
    # logging "had no file paths" and dropping the trigger.
    files: list[tuple[str, str]] = []
    for leaf in _walk_to_leaf_items(item):
        for media in getattr(leaf, "media", None) or []:
            for part in getattr(media, "parts", None) or []:
                file_path = getattr(part, "file", None)
                if file_path:
                    files.append((str(getattr(leaf, "ratingKey", "") or ""), str(file_path)))

    display_title = _format_plex_title_from_item(item)
    return files, display_title


def _walk_to_leaf_items(item) -> list:
    """Return the playable leaf items under ``item``.

    Movies / Episodes / Tracks are already leaves. Shows yield every
    episode across all seasons; Seasons yield their episodes. Anything
    else with ``.episodes()`` yields those, otherwise the item itself is
    returned and the caller's media-walk handles the "no parts" case.

    Wrapped in retry_plex_call so transient API hiccups don't drop the
    webhook silently — the lazy ``.episodes()`` call hits the Plex
    server, and a network blip would otherwise propagate as an empty
    paths list.
    """
    from ..plex_client import retry_plex_call

    item_type = (getattr(item, "type", "") or "").lower()
    if item_type in {"movie", "episode", "track", "clip"}:
        return [item]
    try:
        if hasattr(item, "episodes"):
            return list(retry_plex_call(item.episodes) or [])
    except Exception as exc:
        logger.warning(
            "Plex webhook: could not enumerate child items for {!r} (type={}, ratingKey={}): {}. "
            "Falling back to the parent item: file paths may be missing.",
            getattr(item, "title", "?"),
            item_type or "?",
            getattr(item, "ratingKey", "?"),
            exc,
        )
    return [item]


def _classify_plex_event(data: dict) -> tuple[str, tuple | None]:
    """Decide what to do with a parsed Plex webhook payload's top-level event.

    Returns ``(event_name, early_response)``. ``early_response`` is non-None
    when the dispatcher should reply immediately (test ping, master switch
    off, or non-library.new noise event) — the tuple is the
    ``(jsonify_body, status)`` to return verbatim. ``early_response`` is
    None when the event is a real ``library.new`` that needs full path
    resolution + dispatch.

    History entries for the early-exit cases are written here so the caller
    doesn't repeat the wiring. Events that aren't about new media (playback and
    the like) get none: every Play would push real imports out of the history.
    """
    event = str(data.get("event", "")).strip()

    if event == "test.ping":
        _add_history_entry("plex", "Test", "", "test", **_url_server_labels())
        return event, (jsonify({"success": True, "message": "Plex webhook endpoint reachable"}), 200)

    settings = get_settings_manager()
    if not settings.get("webhook_enabled", True):
        if event == "library.new":
            _add_history_entry("plex", event, "", "disabled", **_url_server_labels())
        logger.info("Webhook: Plex event '{}' ignored (master webhook switch off)", event)
        return event, (jsonify({"success": True, "message": "Webhooks disabled"}), 200)

    if event != "library.new":
        # Plex always sends every event the user has subscribed the URL to —
        # ignoring noise like media.play silently is intentional.
        logger.debug("Webhook: Plex event '{}' ignored (not library.new)", event)
        return event, (jsonify({"success": True, "message": f"Ignored event: {event}"}), 200)

    return event, None


def _sent_by_another_plex(payload: dict, identity: str | None) -> bool:
    """Whether a Plex webhook names a different Plex server than the one with ``identity``.

    Plex webhooks belong to the plex.tv account: ``library.new`` is sent for every library the account can use,
    other people's shared servers included, and a ratingKey means nothing outside its own server. When the payload
    carries no ``Server.uuid`` or the server has no saved identity (added while it was offline), this is False.
    """
    uuid = str(_as_dict(payload.get("Server")).get("uuid") or "").strip()
    return bool(uuid and identity and uuid != identity)


def _plex_lookup_identity(server_id: str | None) -> str | None:
    """The saved identity of the Plex server a ratingKey would be looked up on."""
    # As ``derive_legacy_plex_view`` picks it: the named enabled Plex, else the first enabled one.
    enabled = [
        e
        for e in get_settings_manager().get("media_servers") or []
        if isinstance(e, dict) and str(e.get("type") or "").lower() == "plex" and e.get("enabled", True)
    ]
    entry = next((e for e in enabled if e.get("id") == server_id), enabled[0] if enabled else {})
    return entry.get("server_identity") or None


def _resolve_plex_source_server_id(payload: dict) -> str | None:
    """Map a native Plex webhook payload to a configured ``media_servers[].id``.

    Two routing signals are checked, in precedence order:

    1. ``?server_id=`` query string — explicit operator pin. The value
       must match a persisted ``media_servers[].id`` exactly, as on the
       Sonarr/Radarr URLs, and beats any payload heuristic.
    2. ``payload["Server"]["uuid"]`` — Plex sends the source server's
       ``machineIdentifier`` in every webhook. We match it against each
       enabled Plex's persisted ``server_identity`` (captured at
       test-connection time). Locally-generated UUIDs never appear in
       vendor payloads, so we match on identity, not id.

    Returns ``None`` when nothing matches — the caller should treat that
    as "fall back to the first enabled Plex". Identity collisions (the
    extremely rare cloned-VM case where two configured Plex installs
    share the same machineIdentifier) also return ``None`` because we
    can't tell which one to use; the warning matches webhook_router.py's
    handling of the same case.
    """
    pin_id = (request.args.get("server_id") or "").strip() or None

    raw_servers: list[dict[str, Any]] = get_settings_manager().get("media_servers") or []

    if pin_id:
        # Strict pin validation: id must point at an ENABLED PLEX entry.
        # Accepting any id and letting ``derive_legacy_plex_view`` filter
        # downstream would silently fall back to media_servers[0]'s view
        # — the same first-Plex ghost this whole helper exists to
        # eliminate — when the operator pinned a typo'd id, a disabled
        # Plex, or (worse) an Emby/Jellyfin id by mistake.
        match = next(
            (
                e
                for e in raw_servers
                if isinstance(e, dict)
                and e.get("id") == pin_id
                and (e.get("type") or "").lower() == "plex"
                and e.get("enabled", True)
            ),
            None,
        )
        if match is not None:
            return pin_id
        logger.warning(
            "Plex webhook routing: ``?server_id={!r}`` doesn't match any enabled Plex server "
            "(it may be disabled, a different server type, or a typo). Falling back to payload-uuid "
            "matching. Check the URL registered with this Plex on the Servers page.",
            pin_id,
        )

    server_block = payload.get("Server") if isinstance(payload, dict) else None
    payload_uuid = ""
    if isinstance(server_block, dict):
        raw_uuid = server_block.get("uuid")
        if isinstance(raw_uuid, str):
            payload_uuid = raw_uuid.strip()
    if not payload_uuid:
        return None

    matches = [
        e
        for e in raw_servers
        if isinstance(e, dict)
        and (e.get("type") or "").lower() == "plex"
        and e.get("enabled", True)
        and e.get("server_identity") == payload_uuid
    ]
    if len(matches) == 1:
        return str(matches[0].get("id") or "") or None
    if len(matches) > 1:
        logger.warning(
            "Plex webhook routing: two or more configured Plex servers share the same "
            "machineIdentifier ({!r}, {} matches). Can't tell which one this webhook came from: "
            "falling back to the default Plex server. Fix by re-installing one server so it has a "
            "fresh identity, or pin the URL with ``?server_id=<id>``.",
            payload_uuid,
            len(matches),
        )
    return None


def _resolve_plex_webhook_paths_and_title(
    metadata: dict,
    rating_key,
    *,
    server_id: str | None = None,
) -> tuple[list[str], str]:
    """Recover the file paths + display title for a library.new Plex webhook.

    Tries the cheap path first: file paths embedded in the payload's
    ``Media[].Part[].file`` fields. Plex includes these inconsistently
    (present for some media types but not all), so falls back to a Plex
    API lookup by ratingKey when the embedded paths or title are missing.

    Args:
        metadata: The ``Metadata`` block of the Plex webhook payload.
        rating_key: The Plex ``ratingKey`` from the same payload.
        server_id: Optional ``media_servers[].id`` of the originating
            Plex (resolved from the payload's ``Server.uuid`` or a
            ``?server_id=`` query override). Forwarded to the ratingKey
            lookup so multi-Plex installs hit the right server.

    Returns ``(paths, display_title)``. Either may be empty if every
    resolution strategy fails — the caller is responsible for the
    "couldn't recover" warning + history entry.
    """
    raw_title = str(metadata.get("title", "")).strip() or "Plex item"
    display_title = _format_plex_title_from_metadata(metadata)

    paths: list[str] = []
    media_list = metadata.get("Media")
    if isinstance(media_list, list):
        for media in media_list:
            parts = _as_dict(media).get("Part")
            if isinstance(parts, list):
                for part in parts:
                    file_path = _as_dict(part).get("file")
                    if isinstance(file_path, str) and file_path.strip():
                        paths.append(file_path.strip())

    if not paths or display_title is None:
        resolved_paths, resolved_title = _resolve_plex_paths_from_rating_key(
            rating_key,
            server_id=server_id,
        )
        if not paths:
            paths = resolved_paths
        if display_title is None:
            display_title = resolved_title

    if display_title is None:
        display_title = raw_title

    return paths, display_title


@webhooks_bp.route("/plex", methods=["POST"])
@_authenticate_webhook
@_validate_webhook_delay
def plex_webhook():
    """Receive native Plex webhook payloads (Plex Pass).

    Plex POSTs ``multipart/form-data`` with a JSON ``payload`` field on
    server events.  We only act on ``library.new`` events; everything
    else (media.play, media.rate, library.on.deck, etc.) is acknowledged
    with 200 so Plex doesn't retry.

    The endpoint also accepts two synthetic events used by the UI:

    * ``test.ping`` — sent by the "Test reachability" button.  Returns
      success without resolving paths or scheduling work, and records a
      "test" history entry so the user can see it landed.
    * ``library.new`` payloads with no Metadata are treated as malformed.
    """
    data, parse_error = _extract_plex_payload(request)
    if data is None:
        logger.warning(
            "Webhook from {}: Plex request ignored: {} (Content-Type={}). "
            "Other Plex webhooks are still being accepted. "
            "Plex normally sends multipart/form-data with a 'payload' field; if you're seeing this "
            "repeatedly, re-register it from Servers → your Plex server → Webhook & Scanner → Register with Plex.",
            request.remote_addr,
            parse_error,
            request.content_type,
        )
        return jsonify({"success": False, "error": parse_error}), 400

    _event, early = _classify_plex_event(data)
    if early is not None:
        return early

    metadata = _as_dict(data.get("Metadata"))
    rating_key = metadata.get("ratingKey")

    # Multi-Plex routing: figure out which configured Plex this webhook
    # came from BEFORE we fall back to a ratingKey lookup that needs
    # to hit that exact server. Two signals, in precedence:
    #   1. ``?server_id=`` query string — explicit operator pin, as on
    #      the Sonarr URL. Wins because it's an explicit deployment
    #      decision, not a heuristic.
    #   2. ``Server.uuid`` in the payload matched against each
    #      configured Plex's persisted ``server_identity`` (captured
    #      from a successful test-connection probe — Plex's
    #      ``machineIdentifier``). The locally-generated id never
    #      appears in vendor payloads, so we match on identity, not id.
    # ``None`` when nothing matches: the lookup then uses the first
    # enabled Plex.
    resolved_server_id = _resolve_plex_source_server_id(data)

    # A ``?server_id=`` pin is the user's own choice of server; without one, don't look another server's item up.
    pinned = resolved_server_id is not None and resolved_server_id == request.args.get("server_id", "").strip()
    if not pinned and _sent_by_another_plex(data, _plex_lookup_identity(resolved_server_id)):
        title = _format_plex_title_from_metadata(metadata) or str(metadata.get("title", "")).strip() or "Plex item"
        logger.info("Webhook: Plex 'library.new' for {!r} ignored: sent by another Plex server", title)
        _add_history_entry("plex", "library.new", title, "ignored", **_server_labels(resolved_server_id))
        return jsonify({"success": True, "message": f"Ignored '{title}': sent by another Plex server"}), 200

    if not rating_key:
        raw_title = str(metadata.get("title", "")).strip() or "Plex item"
        fallback_display = _format_plex_title_from_metadata(metadata) or raw_title
        logger.warning(
            "Plex 'library.new' webhook for {!r} arrived without a ratingKey: we can't look the item up. "
            "Plex usually includes this; if you see this often the webhook source may be a third-party tool "
            "sending a stripped-down payload. Payload structure for diagnosis: {}",
            fallback_display,
            _summarize_payload(data),
        )
        _add_history_entry(
            "plex", "library.new", fallback_display, "ignored_no_path", **_server_labels(resolved_server_id)
        )
        return jsonify({"success": False, "error": "Missing Metadata.ratingKey"}), 400

    paths, display_title = _resolve_plex_webhook_paths_and_title(
        metadata,
        rating_key,
        server_id=resolved_server_id,
    )

    if not paths:
        logger.warning(
            "Plex 'library.new' webhook for {!r} (ratingKey={}) had no file paths attached and we "
            "couldn't recover any from a Plex API lookup either. The item won't be processed. "
            "This usually means Plex hasn't finished analyzing the file yet: it should fire again "
            "when analysis completes. If it doesn't, trigger a 'Refresh Metadata' on that item in Plex.",
            display_title,
            rating_key,
        )
        _add_history_entry(
            "plex", "library.new", display_title, "ignored_no_path", **_server_labels(resolved_server_id)
        )
        return (
            jsonify(
                {
                    "success": True,
                    "message": (f"No file paths found for '{display_title}' (ratingKey={rating_key})"),
                }
            ),
            200,
        )

    # Thread the resolved Plex server through to the dispatcher so:
    #   1. The Jobs UI's source chip / server column shows the right Plex.
    #   2. The dedup key ``(source, server_id, canonical_path)`` doesn't
    #      collapse Plex-A and Plex-B events for the same path within the
    #      dedup window.
    #   3. The orchestrator's full-scan gate sees a
    #      pin and routes the webhook job to that Plex only — without
    #      this the gate's ``enabled_plex_count >= 2`` branch fans the
    #      path out to both Plex servers (double processing).
    # Every resolved path is scheduled: a show or season add resolves to all its episodes (_walk_to_leaf_items).
    queued = _schedule_webhook_files("plex", display_title, paths, resolved_server_id)

    if not queued:
        return _not_queued_response(display_title)

    _add_history_entry("plex", "library.new", display_title, "queued", **_server_labels(resolved_server_id))
    return (
        jsonify({"success": True, "message": f"Job created for '{display_title}'"}),
        202,
    )


@webhooks_bp.route("/custom", methods=["POST"])
@_authenticate_webhook
@_validate_webhook_delay
def custom_webhook():
    """Receive custom webhook payloads (e.g. from Tdarr, scripts, or other tools).

    Expected JSON body:
        file_path  (str):        Single file path to process.
        file_paths (list[str]):  Multiple file paths to process.
        title      (str, opt):   Display label for history/jobs (defaults to first basename).
        eventType  (str, opt):   Set to "Test" to verify connectivity without processing.

    At least one of ``file_path`` or ``file_paths`` is required (unless eventType is "Test").
    """
    data, _event_type, response = _open_delivery(
        "custom",
        "Custom",
        "Custom webhooks need a JSON body with at least 'file_path' (string) or 'file_paths' (array of strings). "
        "Confirm Content-Type: application/json on the sender's side.",
        unnamed_event="Custom",
    )
    if response is not None:
        return response

    paths = _extract_custom_paths(data)
    if not paths:
        logger.debug("Webhook: Custom payload had no extractable file path. Structure: {}", _summarize_payload(data))
        _add_history_entry("custom", "Custom", "", "ignored_no_path", **_url_server_labels())
        return (
            jsonify(
                {
                    "success": False,
                    "error": "Payload must include 'file_path' (string) or 'file_paths' (array of strings)",
                }
            ),
            400,
        )

    title = str(data.get("title", "")).strip() or os.path.basename(paths[0])

    server_id = (request.args.get("server_id") or "").strip() or None
    queued = _schedule_webhook_files("custom", title, paths, server_id)
    if not queued:
        return _not_queued_response(title)

    _add_history_entry("custom", "Custom", title, "queued", **_url_server_labels())

    noun = "file" if len(queued) == 1 else "files"
    return (
        jsonify(
            {
                "success": True,
                "message": f"Job created for {len(queued)} {noun}",
            }
        ),
        202,
    )


def _extract_custom_paths(data: dict) -> list[str]:
    """Extract file paths from a custom webhook payload.

    Accepts ``file_path`` (single string) or ``file_paths`` (list of strings).
    Returns a de-duplicated list of non-empty, normalized paths.
    """
    raw_paths: list[str] = []

    single = data.get("file_path")
    if isinstance(single, str) and single.strip():
        raw_paths.append(single.strip())

    multi = data.get("file_paths")
    if isinstance(multi, list):
        for item in multi:
            if isinstance(item, str) and item.strip():
                raw_paths.append(item.strip())

    return _dedupe_normalised_paths(raw_paths)


@webhooks_bp.route("/history")
@api_token_required
def get_webhook_history():
    """Return recent webhook events (newest first)."""
    with _history_lock:
        events = list(reversed(_webhook_history))
    return jsonify({"events": events})


@webhooks_bp.route("/history", methods=["DELETE"])
@api_token_required
def clear_webhook_history():
    """Clear all webhook history (memory and disk)."""
    with _history_lock:
        _webhook_history.clear()
    _save_history_to_disk()
    return jsonify({"success": True})


@webhooks_bp.route("/pending")
@api_token_required
def get_pending_webhooks():
    """Return waiting webhook jobs and debounce batches with countdown info."""
    now = datetime.now(UTC).timestamp()
    pending = []
    with _pending_lock:
        for key, batch in _pending_batches.items():
            fire_at = batch.get("fire_at", 0)
            remaining = max(0, fire_at - now)
            titles = batch.get("titles", [])
            pending.append(
                {
                    "key": key,
                    "source": batch.get("source", key),
                    "file_count": len(batch.get("file_paths", set())),
                    "first_title": titles[0] if titles else "",
                    "fire_at": datetime.fromtimestamp(fire_at, tz=UTC).isoformat() if fire_at else None,
                    "remaining_seconds": round(remaining, 1),
                }
            )
    return jsonify({"pending": pending})


def _fire_pending_batch_now(debounce_key: str, job_id: str | None = None) -> bool | None:
    """Atomically close a batch now; its processing still runs asynchronously.

    Returns:
        None when no batch was waiting under the key (for ``job_id``); else whether its job was started.
    """
    with _pending_lock:
        batch = _pending_batches.get(debounce_key)
        if batch is None or (job_id is not None and batch["job_id"] != job_id):
            return None
        started = _execute_webhook_job(debounce_key)
        if started:
            logger.info(
                "Webhooks waiting under {!r}: job {} started now on request.", debounce_key, batch.get("job_id")
            )
        return started


def find_pending_batch_key_for_job(job_id: str) -> str | None:
    """Locate the in-memory ``debounce_key`` whose batch is bound to
    ``job_id`` (the Job created at batch-open).

    Returns the matching key, or ``None`` when no live batch carries
    that Job id — already fired, never existed, or container restart
    cleared the in-memory dict. Caller is responsible for translating
    ``None`` into a 404 / 409.
    """
    if not job_id:
        return None
    with _pending_lock:
        for key, batch in _pending_batches.items():
            if batch.get("job_id") == job_id:
                return key
    return None


@webhooks_bp.route("/pending/<path:debounce_key>/fire-now", methods=["POST"])
@api_token_required
def fire_pending_webhook_now(debounce_key: str):
    """Skip the debounce delay and dispatch this batch immediately.

    The debounce window exists so an *arr that drops 30 episodes in 5
    seconds gets one job, not 30. But once the user can SEE the batch
    and KNOWS what's in it, the wait is just friction. This lets them
    short-circuit it. Cancels the queued threading.Timer + dispatches
    the same callback synchronously so the job appears in the queue
    on the next dashboard tick.
    """
    started = _fire_pending_batch_now(debounce_key)
    if started is None:
        return jsonify({"error": "no pending webhook job with that key"}), 404
    if not started:
        return jsonify({"error": "Couldn't start the job. Its log on the Dashboard says why."}), 500
    return jsonify({"success": True, "fired": debounce_key}), 202
