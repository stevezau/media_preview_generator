"""Shared helpers for route modules.

Provides request parsing, path validation, GPU cache, and utility functions used across
the routes package.
"""

import functools
from collections.abc import Callable
from typing import NoReturn

from flask import Response, abort, current_app, jsonify, make_response, request
from loguru import logger

from ...nodes.link import wire
from ...utils import log_failure as log_failure  # the route modules import it from here
from ...utils import redact_secrets
from ..job_models import PRIORITY_FROM_LABEL, PRIORITY_LABELS
from ..sign_in_limits import limit_failed_sign_ins as limit_failed_sign_ins  # the route modules import
from ..sign_in_limits import limiter as limiter  # these from here
from ..sign_in_limits import note_failed_sign_in as note_failed_sign_in

# One wording per failure, reused by every route that can hit it.
SERVER_NOT_FOUND = "Server not found. Check the Servers page."
SERVER_CLIENT_FAILED = "Couldn't connect to the server. Check its URL and credentials in Edit server, Connection tab."
PATH_NOT_IN_LIBRARY = "That path isn't a file in any server library."


def config_unwritable_response() -> tuple[Response, int] | None:
    """The 503 for a request that needs the config folder while it can't be written; None when it can.

    A job would burn CPU while every job-state save fails and the Jobs page looks frozen; a schedule change would be
    lost.
    """
    from ..config_health import probe_config_health

    health = probe_config_health(current_app.config.get("CONFIG_DIR", "/config"))
    if health["writable"]:
        return None
    logger.error("Refused {} {}: {} {}", request.method, request.path, health["detail"], health["hint"])
    return jsonify({"error": health["detail"], "hint": health["hint"], "config_health": health}), 503


def redacted(value):
    """``value`` with secrets masked in every text it holds: a client's result can quote a URL or header it failed
    on."""
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, dict):
        return {key: redacted(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return type(value)(redacted(item) for item in value)
    return value


def require_writable_config(view: Callable) -> Callable:
    """Answer 503 instead of running a route while :func:`config_unwritable_response` has one."""

    @functools.wraps(view)
    def wrapper(*args, **kwargs):
        return config_unwritable_response() or view(*args, **kwargs)

    return wrapper


def param_to_bool(value, default: bool) -> bool:
    """Coerce a request parameter (query-string or JSON) to bool.

    Uses the same truthy set as config.py ``get_value`` for consistency.
    """
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("true", "1", "yes")


def api_error(error: str, status: int, **extra: object) -> tuple[Response, int]:
    """The one shape of a failed answer: ``{"error": error}``, plus the ``extra`` keys a page or caller reads."""
    return jsonify({**extra, "error": error}), status


def refuse(message: str, status: int = 400) -> NoReturn:
    """End this request with ``{"error": message}``."""
    abort(make_response(api_error(message, status)))


def refuse_node(kind: str, message: str) -> tuple[Response, int]:
    """What a node that calls this app is answered when its request is refused (``kind`` is a ``wire.KIND_*``)."""
    return jsonify(wire.error_body(kind, message)), wire.KIND_STATUS[kind]


def read_json_object(*, may_be_empty: bool = False, needs: str = "") -> dict:
    """The request's JSON body, which has to be an object; anything else ends the request with a JSON 400.

    Not for webhook receivers: other apps send those bodies, with and without a JSON content type.

    Args:
        may_be_empty: Read an empty body as ``{}``, for a route that has a default for every field.
        needs: What the object has to hold ("a path"), named when the body isn't an object.

    Returns:
        The body.
    """
    data = request.get_json(silent=True)
    if isinstance(data, dict):
        return data
    if data is not None:
        refuse(f"The request body must be a JSON object{f' with {needs}' if needs else ''}")
    # get_json answers None both for no body and for a body it can't read (no JSON content type, a trailing comma).
    # The length covers a form body that something already read.
    if may_be_empty and not request.content_length and not request.get_data(cache=True):
        return {}
    refuse("The request body must be JSON")


def read_priority(data: dict, default: int) -> int:
    """The body's ``priority`` (1, 2, 3, high, normal or low); a JSON 400 for anything else.

    ``web.job_models.parse_priority`` reads stored values and falls back to Normal; a caller asking for a priority that
    doesn't exist has to hear about it.

    Args:
        data: The request body.
        default: The priority when the body names none.
    """
    if "priority" not in data:
        return default
    raw = data["priority"]
    priority = None
    if isinstance(raw, str):
        priority = PRIORITY_FROM_LABEL.get(raw.strip().lower())
    elif type(raw) is int and raw in PRIORITY_LABELS:  # a bool is an int too, and true isn't a priority
        priority = raw
    if priority is None:
        refuse("priority must be 1, 2, 3, high, normal or low")
    return priority


def resolve_plex_credentials(url: str | None, token: str | None, settings) -> tuple[str | None, str | None]:
    """Fill in a missing Plex URL or token from the saved settings.

    The saved token is only used for the saved URL. A caller-chosen URL must come with its own token, otherwise the
    saved token would be sent to a host of the caller's choosing.
    """
    stored_url = settings.plex_url
    url = url or stored_url
    if not token and url and stored_url and url.strip().rstrip("/") == stored_url.strip().rstrip("/"):
        token = settings.plex_token
    return url, token


def get_media_servers() -> list[dict]:
    """Read the persisted ``media_servers`` array as a list (default empty)."""
    from ..settings_manager import get_settings_manager

    raw = get_settings_manager().get("media_servers") or []
    return list(raw) if isinstance(raw, list) else []


def save_media_servers(servers: list[dict]) -> None:
    """Atomically persist ``servers`` back into settings."""
    from ..settings_manager import get_settings_manager

    get_settings_manager().set("media_servers", servers)


def update_server_entry(server_id: str, mutate: Callable[[dict], None]) -> dict | None:
    """Apply ``mutate`` to the saved entry for ``server_id`` and persist it, all under the settings lock.

    The entry is re-read inside the lock, so a slow network call made beforehand never overwrites a concurrent edit
    with a stale copy.

    Returns:
        The updated entry, or ``None`` when the server no longer exists.
    """
    from ..settings_manager import get_settings_manager

    with get_settings_manager().locked():
        servers = get_media_servers()
        for i, entry in enumerate(servers):
            if isinstance(entry, dict) and entry.get("id") == server_id:
                updated = dict(entry)
                mutate(updated)
                servers[i] = updated
                save_media_servers(servers)
                return updated
    return None
