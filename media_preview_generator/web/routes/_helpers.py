"""Shared helpers for route modules.

Provides request parsing, path validation, GPU cache, and utility functions used across
the routes package.
"""

import functools
import itertools
import os
import threading
import time
from collections.abc import Callable
from typing import NoReturn

from flask import Response, abort, current_app, g, jsonify, make_response, render_template, request
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from loguru import logger

from ...gpu.ffmpeg_capabilities import FFmpegNoAnswerError, no_answer_wait_s
from ...utils import redact_secrets, redacted_traceback
from ..auth import held_back_response, note_wrong_token, token_wait_s
from ..jobs import PRIORITY_FROM_LABEL, PRIORITY_LABELS
from ._paths import clean_absolute_path

# One wording per failure, reused by every route that can hit it.
SERVER_NOT_FOUND = "Server not found. Check the Servers page."
SERVER_CLIENT_FAILED = "Couldn't connect to the server. Check its URL and credentials in Edit server, Connection tab."
PLEX_NOT_CONFIGURED = "Plex isn't set up yet. Add its URL and token on the Servers page."
PATH_OUTSIDE_MEDIA_ROOT = "That path is outside the media folder."
PATH_NOT_IN_LIBRARY = "That path isn't a file in any server library."

# Safe root directories for user-provided paths. All user-supplied
# paths must resolve within these directories before any filesystem
# operations are performed. Defaults to "/" (no restriction beyond
# null-byte / symlink-escape sanitisation in _safe_resolve_within),
# since this is a self-hosted single-operator app and the user is
# also the operator. Operators who want defense-in-depth can pin the
# allowed root via env var (e.g. PLEX_DATA_ROOT=/plex).
PLEX_DATA_ROOT = os.path.realpath(os.environ.get("PLEX_DATA_ROOT", "/"))
MEDIA_ROOT = os.path.realpath(os.environ.get("MEDIA_ROOT", "/"))

# Rate limiter — only applied to specific endpoints (login, auth).
# Dashboard APIs are exempt since they poll frequently.
limiter = Limiter(
    key_func=get_remote_address,
    default_limits=[],
    storage_uri=os.environ.get("RATELIMIT_STORAGE_URL", "memory://"),
)


def _sign_in_failed(_response: Response) -> bool:
    return bool(g.get("sign_in_failed"))


def note_failed_sign_in() -> None:
    """Count this request's wrong token, for :func:`limit_failed_sign_ins` and for every other way in."""
    g.sign_in_failed = True
    note_wrong_token()


def limit_failed_sign_ins(per_client: str) -> Callable[[Callable], Callable]:
    """Answer 429 once a sign-in route has seen too many wrong tokens; a right one is never counted.

    Args:
        per_client: The route's own limit for each client address (``"5 per minute"``).

    Returns:
        A decorator for the route, which reports each wrong token with :func:`note_failed_sign_in`.
    """
    client_limit = limiter.limit(per_client, methods=["POST"], deduct_when=_sign_in_failed)

    def decorate(view: Callable) -> Callable:
        @functools.wraps(view)
        def guarded(*args, **kwargs):
            wait_s = token_wait_s() if request.method == "POST" else 0
            if not wait_s:
                return view(*args, **kwargs)
            if request.endpoint == "main.login":
                return render_template("login.html", rate_limited=True), 429, {"Retry-After": str(wait_s)}
            return held_back_response(wait_s)

        return client_limit(guarded)

    return decorate


# GPU detection cache (GPUs don't change at runtime).
# Detection runs once on first access; call rescan_gpu_cache() to force a re-scan.
_gpu_cache: dict = {"result": None}
_gpu_cache_lock = threading.Lock()
# Held for a whole detection run so concurrent callers share one run instead of probing the same GPUs twice.
# Never taken while holding the settings lock: callers that resize the pool detect first, then take that lock.
_gpu_detect_lock = threading.Lock()
# Why FFmpeg gave the last detection no answer; empty when it answered. While set, the cache holds the last GPUs that were
# found (none on a first detection) and a thread runs detection again. Detection writes all three under _gpu_detect_lock.
_gpu_no_answer = ""
_gpu_last_found: list[dict] = []
_gpu_retry_running = False
# The error that ended the last detection, for any other reason; empty when it ran through.
_gpu_check_error = ""


def config_unwritable_response() -> tuple[Response, int] | None:
    """The 503 for starting a job while the config folder can't be written; None when it can.

    FFmpeg would burn CPU while every job-state save fails and the Jobs page looks frozen.
    """
    from ..config_health import probe_config_health

    health = probe_config_health(current_app.config.get("CONFIG_DIR", "/config"))
    if health["writable"]:
        return None
    logger.error("Refusing to start a job: {} {}", health["detail"], health["hint"])
    return jsonify({"error": health["detail"], "hint": health["hint"], "config_health": health}), 503


def log_failure(level: str, what: str, exc: BaseException) -> None:
    """Log an unexpected error with its type, message and traceback, secrets masked.

    Args:
        level: The loguru level name.
        what: What failed.
        exc: The error.
    """
    logger.opt(depth=1).log(
        level, "{}: {}: {}\n{}", what, type(exc).__name__, redact_secrets(str(exc)), redacted_traceback(exc)
    )


def redacted(value):
    """``value`` with secrets masked in every text it holds: a client's result can quote a URL or header it failed on."""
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


def _param_to_bool(value, default: bool) -> bool:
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

    ``web.jobs.parse_priority`` reads stored values and falls back to Normal; a caller asking for a priority that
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


def _is_within_base(base_path: str, candidate_path: str) -> bool:
    """Return True if candidate_path is inside (or equal to) base_path.

    Both paths are resolved via os.path.realpath before comparison.
    Uses a trailing-separator check to avoid prefix collisions
    (e.g. /plex2 should not match /plex).
    """
    base_real = os.path.realpath(base_path)
    candidate_real = os.path.realpath(candidate_path)
    if base_real == candidate_real:
        return True
    if base_real == os.sep:
        return True
    base_with_sep = base_real if base_real.endswith(os.sep) else base_real + os.sep
    return candidate_real.startswith(base_with_sep)


def _safe_resolve_within(user_path: str, allowed_root: str) -> str | None:
    """Resolve a user-provided path and verify it stays within *allowed_root*.

    Returns the canonical absolute path on success, or ``None`` when the
    path contains null bytes or escapes the allowed root directory.

    The implementation uses ``os.path.normpath`` followed by a
    ``str.startswith`` guard, which is the pattern recognised by CodeQL
    as path-traversal sanitisation (py/path-injection).
    """
    if "\x00" in user_path:
        return None

    normalized = os.path.normpath(user_path)
    resolved = os.path.realpath(normalized)
    root_real = os.path.realpath(allowed_root)

    if resolved == root_real:
        return resolved
    if root_real == os.sep:
        return resolved
    if not resolved.startswith(root_real + os.sep):
        return None

    return resolved


def user_path_within(user_path: str, allowed_root: str) -> str | None:
    """A user's absolute path to work on, normalised, with its symlinks kept; None when it leaves *allowed_root*.

    A relative path is refused: it would name something under the app's own working folder.
    ``_safe_resolve_within`` makes the check, on the path the links lead to. The path itself is returned as it was
    given because libraries are matched by folder: a show folder that links to another disk is in its library, and
    the place it links to is in none.
    """
    absolute = clean_absolute_path(user_path)
    if absolute is None or _safe_resolve_within(absolute, allowed_root) is None:
        return None
    # POSIX keeps two leading slashes, and "//media/TV" is in no library either.
    return absolute[1:] if absolute.startswith("//") else absolute


def _ensure_gpu_cache() -> list[dict]:
    """Run GPU detection once, cache the result and return it.

    Single-flight: while one caller detects, concurrent callers wait for its result instead of running their own.

    Returns:
        The detected GPUs (one dict per GPU; an empty list when none were found or detection failed). When FFmpeg gave
        no answer, the last GPUs found, and :func:`gpu_check_unfinished` says so. Never None, even if a re-scan clears
        the cache right after this returns.
    """
    with _gpu_cache_lock:
        if _gpu_cache["result"] is not None:
            return _gpu_cache["result"]

    with _gpu_detect_lock:
        with _gpu_cache_lock:
            if _gpu_cache["result"] is not None:
                return _gpu_cache["result"]
        return _detect_gpus_again()


def rescan_gpu_cache() -> list[dict]:
    """Run GPU detection now and return its result; other callers get the old list until it's done."""
    with _gpu_detect_lock:
        return _detect_gpus_again()


def _working_devices(gpus: list[dict]) -> set[str]:
    return {gpu["device"] for gpu in gpus if gpu.get("status") != "failed"}


def _detect_gpus_again() -> list[dict]:
    """Detect, and if this is the answer FFmpeg didn't give before, add the new GPUs' workers. Call while holding
    ``_gpu_detect_lock``."""
    was_unknown = bool(_gpu_no_answer)
    before = _working_devices(_gpu_last_found)
    gpus = _detect_and_cache_gpus()
    # Only when GPUs were added and none lost: a busy GPU can fail its test, and the refresh would drop its workers.
    if was_unknown and not _gpu_no_answer and _working_devices(gpus) > before:
        # On its own thread: the caller may hold a lock the worker pool needs.
        threading.Thread(target=_add_late_gpu_workers, name="late-gpu-workers", daemon=True).start()
    return gpus


def gpu_check_unfinished() -> str:
    """What to tell the user while FFmpeg's silence leaves the GPUs unknown; empty when detection has an answer."""
    reason = _gpu_no_answer
    if not reason:
        return ""
    meanwhile = "keeps the GPUs it found before" if _gpu_last_found else "uses the CPU"
    return f"The GPU check didn't finish: FFmpeg {reason}. This app tries again by itself and {meanwhile} until then."


def gpu_check_problem() -> str:
    """Why the last detection doesn't say which GPUs there are: FFmpeg's silence or an error. Empty when it does."""
    return gpu_check_unfinished() or _gpu_check_error


def gpu_check_error() -> str:
    """What to tell the user when the last detection ended in an error; empty when it didn't."""
    if gpu_check_unfinished() or not _gpu_check_error:
        return ""
    return (
        f"The GPU check failed: {redact_secrets(_gpu_check_error)}. The Logs page has the details. "
        "Use Rescan GPUs to try again."
    )


def _note_unanswered_detection(reason: str) -> None:
    """Remember that the GPUs aren't known and have detection run again. Call while holding ``_gpu_detect_lock``."""
    global _gpu_no_answer, _gpu_retry_running
    first = not _gpu_no_answer
    _gpu_no_answer = reason
    logger.log("WARNING" if first else "DEBUG", "{}", gpu_check_unfinished())
    if not _gpu_retry_running:
        _gpu_retry_running = True
        _start_gpu_retries()


def _start_gpu_retries() -> None:
    threading.Thread(target=_retry_unanswered_detection, name="gpu-detect-retry", daemon=True).start()


def _retry_unanswered_detection(sleep: Callable[[float], None] = time.sleep) -> None:
    """Run detection again after growing waits until FFmpeg answers (or a rescan got an answer). A thread, not the next
    caller as the Vulkan probe has it: jobs for a GPU-only worker group wait without asking for the GPUs."""
    global _gpu_retry_running
    for failures in itertools.count(1):
        sleep(no_answer_wait_s(failures))
        with _gpu_detect_lock:
            if _gpu_no_answer:
                _detect_gpus_again()
            if not _gpu_no_answer:
                _gpu_retry_running = False
                return


def _add_late_gpu_workers() -> None:
    """Give a running worker pool the workers of GPUs found after it was built, and wake the jobs waiting for them."""
    from ..settings_manager import get_settings_manager
    from .api_worker_groups import reconcile_group_settings

    reconcile_group_settings(get_settings_manager())


def _detect_and_cache_gpus() -> list[dict]:
    """Run GPU detection and store the result in the cache. Call only while holding ``_gpu_detect_lock``."""
    global _gpu_no_answer, _gpu_last_found, _gpu_check_error
    _gpu_check_error = ""
    try:
        from ...gpu.detect import detect_all_gpus

        raw_gpus = detect_all_gpus()
        gpus = []
        for gpu_type, device, info in raw_gpus:
            entry = dict(info) if isinstance(info, dict) else {}
            entry.setdefault("type", gpu_type)
            entry.setdefault("device", device)
            entry.setdefault("name", f"{gpu_type} GPU")
            gpus.append(entry)
        with _gpu_cache_lock:
            _gpu_cache["result"] = gpus
        _gpu_last_found = gpus
        if _gpu_no_answer:
            _gpu_no_answer = ""
            logger.info("The GPU check finished on a later try and found {} GPU(s).", len(gpus))
        logger.debug("GPU detection complete: {} GPU(s)", len(gpus))
        return gpus
    except FFmpegNoAnswerError as exc:
        gpus = _gpu_last_found
        with _gpu_cache_lock:
            _gpu_cache["result"] = gpus
        _note_unanswered_detection(str(exc))
        return gpus
    except Exception as e:
        logger.warning(
            "GPU detection failed ({}: {}). "
            "The app will fall back to CPU-only processing: jobs will still run, just slower. "
            "If you have a GPU, check it's visible inside the container "
            "(Docker: --runtime=nvidia / --device /dev/dri:/dev/dri) and use Rescan GPUs under Settings → Processing options → GPU device tuning.",
            type(e).__name__,
            e,
        )
        _gpu_check_error = f"{type(e).__name__}: {e}"
        gpus = _gpu_last_found if _gpu_no_answer else []
        with _gpu_cache_lock:
            _gpu_cache["result"] = gpus
        return gpus


def clear_gpu_cache() -> None:
    """Forget every GPU detection result, for tests. A rescan uses :func:`rescan_gpu_cache`."""
    global _gpu_no_answer, _gpu_last_found, _gpu_check_error
    from ...gpu.vulkan_check import clear_vulkan_check_cache

    with _gpu_cache_lock:
        _gpu_cache["result"] = None
        _gpu_no_answer, _gpu_last_found, _gpu_check_error = "", [], ""
    clear_vulkan_check_cache()
