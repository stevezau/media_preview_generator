"""What arrived: the webhook history and each server's latest delivery."""

import json
import threading
from collections import deque
from datetime import UTC, datetime
from pathlib import Path

from flask import request
from loguru import logger

from ..utils import get_config_dir
from .settings_manager import ServerLabels, saved_server, saved_server_labels

# In-memory log of received webhook events, persisted to disk on each write.
_HISTORY_MAX = 100
webhook_history: deque = deque(maxlen=_HISTORY_MAX)
history_lock = threading.Lock()
# Held from the snapshot to the end of the write, so an older snapshot can't land on top of a newer one. Separate from
# ``history_lock`` so a slow disk doesn't block reading the history.
_history_save_lock = threading.Lock()


def _history_file_path() -> Path:
    """Resolve the persistent webhook history file inside the config directory."""
    return Path(get_config_dir()) / "webhook_history.json"


def load_history_from_disk() -> None:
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
            with history_lock:
                webhook_history.clear()
                webhook_history.extend(entries[-_HISTORY_MAX:])
            logger.debug("Loaded {} webhook history entries from {}", len(webhook_history), path)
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
            with history_lock:
                snapshot = list(webhook_history)
            atomic_json_save_with_backup(str(_history_file_path()), snapshot)
    except Exception as exc:
        logger.warning(
            "Couldn't save the webhook history to {} ({}: {}). Webhooks still work, but the Webhook activity page "
            "will lose recent entries after a restart. Check the config folder is writable and has free space.",
            _history_file_path(),
            type(exc).__name__,
            exc,
        )


# The history's ``server_id`` for a webhook meant for every server. webhook_activity.html labels it.
_EVERY_SERVER = "all"


def add_history_entry(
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
    the batch. ``server_id`` / ``server_name`` / ``server_type`` name the server
    the webhook is pinned to or came from; without one it is recorded as meant
    for every server.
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
        from ..jobs.job_messages import FILE_NAMES_SHOWN

        entry["files_preview"] = files_preview[:FILE_NAMES_SHOWN]
    entry["server_id"] = server_id or _EVERY_SERVER
    if server_name:
        entry["server_name"] = server_name
    if server_type:
        entry["server_type"] = server_type
    with history_lock:
        webhook_history.append(entry)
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
    if saved_server(server_id) is None:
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


def summarize_payload(data: dict, max_depth: int = 2) -> dict | str:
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
            summary[key] = summarize_payload(value, max_depth - 1)
        elif key in _LOGGED_PAYLOAD_KEYS and isinstance(value, str):
            summary[key] = value[:40]
        elif isinstance(value, list | str):
            summary[key] = f"<{type(value).__name__}[{len(value)}]>"
        else:
            summary[key] = f"<{type(value).__name__}>"
    return summary


def url_server_labels() -> ServerLabels:
    """The history's server columns for the ``?server_id=`` of the request's webhook URL."""
    return saved_server_labels((request.args.get("server_id") or "").strip())


def url_server_id() -> str | None:
    return (request.args.get("server_id") or "").strip() or None


def recent_history() -> list[dict]:
    """The kept webhook events, newest first."""
    with history_lock:
        return list(reversed(webhook_history))


def clear_history() -> None:
    """Forget every webhook event, in memory and on disk."""
    with history_lock:
        webhook_history.clear()
    _save_history_to_disk()
