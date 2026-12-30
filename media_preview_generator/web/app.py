"""Flask application factory for the web interface.

Creates and configures the Flask application with SocketIO support.
"""

import hashlib
import hmac
import json
import logging  # stdlib logging only — required to mute werkzeug's own logger; app code must use loguru
import os
import secrets
import threading
import time
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from flask import Flask, abort, jsonify, redirect, render_template, request, url_for
from flask_cors import CORS
from flask_socketio import SocketIO
from flask_wtf.csrf import CSRFError, CSRFProtect
from loguru import logger
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.wrappers import Response as BaseResponse

from ..job_kinds import (
    JOB_KIND_INTRO_CREDITS,
    JOB_KIND_LOUDNESS,
    JOB_KIND_PREVIEWS,
    JOB_KIND_VOICE,
    JOB_KINDS,
    SELF_PAUSED_KINDS,
)
from ..memory_trim import start_memory_trim
from ..nodes.protocol import APP_INSTANCE_HEADER
from ..shutdown import on_shutdown
from ..utils import get_config_dir, parse_bool
from . import settings_manager
from .auth import is_auth_external, log_token_on_startup, validate_proxy_auth_config
from .browser_sessions import ENDED_SESSIONS_FILE, BrowserSessions, EndedSessions
from .job_models import JobStatus
from .jobs import get_job_manager
from .routes.socketio_handlers import guard_live_updates
from .scheduler import get_schedule_manager

if TYPE_CHECKING:
    from .settings_manager import SettingsManager

# Global SocketIO instance
socketio = SocketIO()

# Global CSRF instance
csrf = CSRFProtect()


def run_scheduled_job(
    library_id: str | None = None,
    library_name: str = "",
    config: dict | None = None,
    priority: int | None = None,
    server_id: str | None = None,
    parent_schedule_id: str = "",
) -> None:
    """Create and start the previews job of a schedule tick.

    Must be at module level (not inside create_app) so APScheduler can pickle it for the SQLAlchemy jobstore.

    Args:
        library_id: The one library to scan. Several libraries arrive in ``config`` instead, as
            ``selected_library_ids`` (one server) or ``libraries`` (``{server_id, library_id}`` pairs on several).
        library_name: Human-readable library name.
        config: Job configuration dict.
        priority: Dispatch priority (1=high, 2=normal, 3=low).
        server_id: The server the job publishes to: the schedule's own, or the one the scheduler inferred from its
            libraries. None publishes to every server that owns the files.
        parent_schedule_id: The schedule that spawned this job, so its stop time can pause the job and its next start
            tick can resume it.
    """
    from ..job_kinds import PRIORITY_NORMAL
    from .job_scope import set_library_scope
    from .job_start import failed_unless_started

    job_config = dict(config or {})
    # The scheduler already pinned the server it could infer. A deleted one keeps its pin: the job then says no
    # enabled server matches, where an unpinned one would scan every server.
    labels = settings_manager.saved_server_labels(server_id) if server_id else {}
    set_library_scope(job_config, library_names=[library_id] if library_id else None)
    if server_id:
        job_config["server_id"] = server_id

    job = get_job_manager().create_job(
        library_id=library_id,
        library_name=library_name,
        config=dict(job_config),
        priority=priority if priority is not None else PRIORITY_NORMAL,
        server_id=server_id,
        server_name=labels.get("server_name"),
        server_type=labels.get("server_type"),
        parent_schedule_id=parent_schedule_id or "",
    )
    from ..jobs.start import start_job_async

    with failed_unless_started(job.id):
        start_job_async(job.id, job_config)


def get_cors_origins() -> tuple[str | list[str], bool]:
    """The origins whose pages may read this app's answers, from ``CORS_ORIGINS`` (comma-separated).

    Without it any origin may read the API (``"*"``): such a page has no session, so it has to send the access token
    itself. With ``AUTH_METHOD=external`` every request counts as signed in, so there no other origin may.

    Returns:
        Tuple of ``(origins, is_default_wildcard)``. ``origins`` is ``"*"`` or the list of origins; Socket.IO and
        flask-cors each read a plain string as one origin, so a comma-separated string would match nothing. The second
        field is ``True`` when the wide-open default is in use; callers should warn.
    """
    explicit = [origin.strip() for origin in os.environ.get("CORS_ORIGINS", "").split(",") if origin.strip()]
    if explicit:
        return ("*" if "*" in explicit else explicit), False
    if is_auth_external():
        return [], False
    return "*", True


class TimezoneSettingError(RuntimeError):
    """``TZ`` is neither a time zone name nor a zone file, so the scheduler can't be built."""


def validate_timezone_setting() -> None:
    """Refuse a ``TZ`` the scheduler can't read, before anything is started.

    Raises:
        TimezoneSettingError: With the value and what to set instead.
    """
    value = os.environ.get("TZ", "")
    name = value.lstrip(":")
    # Linux also takes TZ as the path of a zone file.
    if not name or (os.path.isabs(name) and os.path.isfile(name)):
        return
    try:
        ZoneInfo(name)
    except (ValueError, ZoneInfoNotFoundError, OSError) as exc:
        raise TimezoneSettingError(
            f"TZ is set to {value!r}, which isn't a time zone name. Use one such as America/New_York, or remove TZ."
        ) from exc


def _derive_secret(seed: bytes, config_dir: str) -> str:
    """Derive a Flask secret key from a stored seed and deployment-specific salt.

    Uses HMAC-SHA256 so the actual secret is never stored on disk.

    Args:
        seed: Random bytes read from (or generated for) the seed file.
        config_dir: Configuration directory used as an additional salt.

    Returns:
        Hex-encoded derived secret key.

    """
    return hmac.new(seed, config_dir.encode("utf-8"), hashlib.sha256).hexdigest()


def get_or_create_flask_secret(config_dir: str) -> str:
    """Get Flask secret key from environment or persistent seed file.

    The seed file stores random bytes — *not* the secret itself.
    The actual secret is derived at runtime via HMAC-SHA256(seed, config_dir)
    so that sensitive key material is never written to disk in clear text.

    Priority:
    1. FLASK_SECRET_KEY environment variable
    2. Derived from /config/flask_secret.key seed file
    3. Generate new seed, save it, and derive secret

    Args:
        config_dir: Configuration directory path

    Returns:
        Flask secret key string

    """
    # Check environment variable first
    env_secret = os.environ.get("FLASK_SECRET_KEY")
    if env_secret:
        logger.debug("Using Flask secret from FLASK_SECRET_KEY environment variable")
        return env_secret

    # Check for persistent seed file
    seed_file = Path(config_dir) / "flask_secret.key"

    if seed_file.exists():
        try:
            seed = seed_file.read_bytes()
            if seed:
                logger.debug("Using Flask secret derived from seed in {}", seed_file)
                return _derive_secret(seed, config_dir)
        except OSError as e:
            logger.warning(
                "Could not read the saved Flask secret seed file at {} ({}: {}). "
                "A new one is generated. Active web sessions are signed out and must sign in again. "
                "Check the file's permissions to keep sessions across restarts.",
                seed_file,
                type(e).__name__,
                e,
            )

    # Generate new random seed and persist it with restrictive permissions.
    # os.open with 0o600 creates the file atomically with the correct mode
    # to avoid a TOCTOU race between creation and chmod.
    random_seed = os.urandom(32)
    try:
        seed_file.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(seed_file), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, random_seed)
        finally:
            os.close(fd)
        logger.info("Generated new Flask secret seed and saved to {}", seed_file)
    except OSError as e:
        logger.warning(
            "Could not save the Flask secret seed to {} ({}: {}). "
            "The web app will keep running with an in-memory secret, but every restart will sign all "
            "users out (because the secret will be different each time). "
            "Check the config directory is writable (Docker: confirm the volume mount permissions and PUID/PGID).",
            seed_file,
            type(e).__name__,
            e,
        )

    return _derive_secret(random_seed, config_dir)


def _prewarm_caches() -> None:
    """Fill the GPU, Vulkan, ``tonemap_cuda`` and version caches at startup, so the first page load doesn't wait for
    them.

    GPU detection and the version check (GitHub's API) run in background threads. The two FFmpeg probes run here: the
    commands ``processing/ffmpeg_runner.py`` builds depend on their answers. A worker that needs one earlier, such as
    one of a job resumed by this start, runs the probe itself.
    """
    import threading

    def _warm_gpu() -> None:
        try:
            from ..gpu.cache import ensure_gpu_cache

            gpus = ensure_gpu_cache()
            logger.debug("GPU cache pre-warmed")
            from ..gpu.vulkan_check import log_vulkan_warnings

            log_vulkan_warnings(gpus)
        except Exception as exc:
            logger.debug("GPU cache pre-warm failed (non-fatal): {}", exc)

    def _warm_version() -> None:
        try:
            from . import system_info

            system_info.read_version_info()
            logger.debug("Version cache pre-warmed")
        except Exception as exc:
            logger.debug("Version cache pre-warm failed (non-fatal): {}", exc)

    try:
        from ..gpu.vulkan_probe import get_vulkan_device_info

        get_vulkan_device_info()
    except Exception as exc:
        logger.debug("Vulkan probe pre-warm failed (non-fatal): {}", exc)
    try:
        from ..gpu.ffmpeg_capabilities import ffmpeg_has_tonemap_cuda_dovi

        ffmpeg_has_tonemap_cuda_dovi()
    except Exception as exc:
        logger.debug("tonemap_cuda probe pre-warm failed (non-fatal): {}", exc)

    threading.Thread(target=_warm_gpu, name="prewarm-gpu", daemon=True).start()
    threading.Thread(target=_warm_version, name="prewarm-version", daemon=True).start()


# The first wait before asking plex.tv again, doubling up to the longest one.
_PLEX_WEBHOOK_RETRY_S = 60
_PLEX_WEBHOOK_RETRY_MAX_S = 3600


def _start_plex_webhook_secret_move() -> None:
    """Move Plex webhooks still registered with another token (the access token) onto the webhook secret.

    Runs in the background and keeps trying while plex.tv doesn't answer. The old URL keeps working meanwhile.
    """

    def _move() -> None:
        wait = _PLEX_WEBHOOK_RETRY_S
        attempted: set[str] = set()
        while True:
            try:
                if _plex_webhooks_use_the_secret(settings_manager.get_settings_manager(), attempted):
                    return
            except Exception:
                logger.exception("Couldn't check the Plex webhooks registered on plex.tv")
            time.sleep(wait)
            wait = min(wait * 2, _PLEX_WEBHOOK_RETRY_MAX_S)

    threading.Thread(target=_move, name="plex-webhook-secret", daemon=True).start()


def _plex_webhooks_use_the_secret(settings: Any, attempted: set[str] | None = None) -> bool:
    """Put the webhook secret on the Plex webhooks plex.tv lists with another token.

    Args:
        settings: The settings manager.
        attempted: The entries this start has already tried to replace; added to here. One that plex.tv still lists next
            to its replacement is one it wouldn't delete, and is left for the next start.

    Returns:
        True when there is nothing left to do. False when plex.tv didn't answer, or a webhook was just re-registered
        and has still to be seen with the secret.
    """
    from . import plex_webhook_registration as pwh
    from .plex_webhook_registration import own_webhook_urls, server_token, stored_webhook_url

    secret = str(settings.get("webhook_secret") or "").strip()
    attempted = set() if attempted is None else attempted
    outdated: set[str] = set()
    for entry in settings.get("media_servers") or []:
        if not isinstance(entry, dict) or (entry.get("type") or "").lower() != "plex":
            continue
        token = server_token(entry)
        if not token or not stored_webhook_url(entry):
            continue
        try:
            listed = pwh.list_webhooks(token)
        except pwh.PlexWebhookError as exc:
            # plex.tv unreachable, or an error it may not repeat. A rejected token or no Plex Pass won't change.
            if exc.reason in ("network_error", "unknown"):
                logger.debug("Couldn't list the Plex webhooks yet: {}", exc)
                return False
            logger.warning("Couldn't check the Plex webhook of {!r}: {}", entry.get("name") or entry.get("id"), exc)
            continue
        for webhook in pwh.app_webhooks(listed, own_webhook_urls(entry)):
            base = pwh.base_url(webhook)
            replaced = any(pwh.base_url(other) == base and pwh.has_token(other, secret) for other in listed)
            if not pwh.has_token(webhook, secret) and not (webhook in attempted and replaced):
                outdated.add(webhook)
    if not outdated:
        return True
    pwh.reregister_plex_webhooks_after_secret_rotation(settings)
    attempted |= outdated
    return False


def _start_node_registry() -> None:
    """Start the remote nodes' health loop; when the process stops, free the tasks running on nodes, then stop it."""
    from ..nodes.executor import cancel_running_tasks
    from ..nodes.registry import get_registry

    registry = get_registry()
    registry.start()
    on_shutdown(cancel_running_tasks, name="node tasks")
    on_shutdown(registry.stop, name="node registry")


# A retry chain that started longer ago than this is failed at boot instead of resumed: its files may have been moved or
# replaced since, and the user can start them again.
_MAX_CHAIN_AGE_FOR_RESUME = timedelta(hours=24)


def _resume_interrupted_retry_chains_on_startup() -> None:
    """Fail the retry chains that nothing drives any more after a restart (``settle_interrupted_retry_chains``).

    Call after :func:`_requeue_interrupted_on_startup`: run first, this would fail the chain of a retry the requeue is
    about to make pending again.
    """
    try:
        resumed, failed = get_job_manager().settle_interrupted_retry_chains(_MAX_CHAIN_AGE_FOR_RESUME)
        if resumed:
            logger.info(
                "Found {} interrupted retry chain(s) with living children: generic requeue will resume them",
                resumed,
            )
        if failed:
            logger.info("Marked {} retry chain(s) FAILED at restart (stale or no living child)", len(failed))
    except Exception as e:
        logger.warning(
            "Retry chain reconciliation hit an unexpected error ({}: {}): "
            "chains may remain PENDING. Re-trigger the source webhook to resume them.",
            type(e).__name__,
            e,
        )


def get_media_servers_from_settings(config_dir: str) -> list:
    """The saved media servers the mount checks read, ``[]`` when none are saved."""

    settings = settings_manager.get_settings_manager(config_dir)
    servers = settings.get("media_servers", []) or []
    return servers if isinstance(servers, list) else []


def _warn_unhealthy_media_mounts(media_servers: list) -> list[dict[str, str]]:
    """Log a WARNING for each configured media mount that looks unmounted.

    Runs at startup so a stale bind-mount (container captured the empty
    local underlay before the network share mounted) is visible in the
    log immediately — instead of being discovered job-by-job as "missing
    on disk" failures hours later. Aggregates and dedupes
    across every server's ``path_mappings``.

    Returns the issue list (also handy for tests / API surfacing).
    """
    from ..config import media_mount_issues

    # Asked once, so a folder that hasn't answered yet is logged now: nothing asks again until a page is open.
    issues = media_mount_issues(media_servers, stalled_after_s=0)
    for issue in issues:
        if issue["issue"] == "empty":
            logger.warning(
                "Media mount {!r} exists but is EMPTY inside this container: the volume is "
                "probably not mounted (stale bind-mount / unmounted NFS). Every preview job for "
                "files on this disk will fail as 'missing on disk'. Recreate the container after "
                "the share is mounted, or use slave bind-mount propagation.",
                issue["path"],
            )
        elif issue["issue"] == "not_answering":
            logger.warning(
                "Media mount {!r} isn't answering: the share or disk behind it may be offline or stalled. Jobs for "
                "files on it wait or fail until it answers. Check the share on the host.",
                issue["path"],
            )
        else:
            logger.warning(
                "Media mount {!r} does not exist inside this container: check the volume mount "
                "and the path mapping on the Servers page.",
                issue["path"],
            )
    return issues


# How a job kind's leftover jobs are named in the log, and what they do while they stay pending.
_LEFTOVER_JOBS = {
    JOB_KIND_PREVIEWS: (
        "preview",
        "They stay pending and the next resume will start them; cancel them on the dashboard if you don't want them "
        "to run",
    ),
    JOB_KIND_INTRO_CREDITS: (
        "Intro & Credits",
        "They stay pending until a later restart settles them or you cancel them on the dashboard; until then their "
        "schedules skip every run and new webhook follow-ups for the same files can be folded into them instead of "
        "running",
    ),
    JOB_KIND_LOUDNESS: ("Plex loudness", "Cancel them on the dashboard"),
    JOB_KIND_VOICE: ("Plex voice activity", "Cancel them on the dashboard"),
}


def _settle_unrevived(kind: str) -> None:
    """Mark a kind's jobs that a restart left behind and didn't revive as failed.

    A failure is logged and goes no further, so the revived jobs still start.

    Args:
        kind: One of ``JOB_KINDS``.
    """
    try:
        get_job_manager().fail_unrevived_interrupted_jobs(kind)
    except Exception as exc:
        label, consequence = _LEFTOVER_JOBS.get(kind, (kind, "They stay pending; cancel them on the dashboard"))
        logger.warning(
            "Couldn't mark the {} jobs left over from before the restart as failed ({}: {}). {}",
            label,
            type(exc).__name__,
            exc,
            consequence,
        )


def _fail_unrevived_own_runner_jobs() -> None:
    """Settle the leftover jobs of every kind with its own runner.

    Left PENDING they would block their schedule and absorb webhook follow-ups for good.
    """
    for kind in JOB_KINDS:
        if kind in SELF_PAUSED_KINDS:
            _settle_unrevived(kind)


def _fail_unrevived_preview_jobs() -> None:
    """Settle the leftover preview jobs.

    Left PENDING with no thread behind them, the next resume (Resume all, the end of a Pause schedule, a Reprocess while
    paused) would start them: work the restart decided not to revive.
    """
    _settle_unrevived(JOB_KIND_PREVIEWS)


def _requeue_interrupted_on_startup(config_dir: str) -> None:
    """Revive jobs that were running or pending when the server last stopped.

    Reads the ``auto_requeue_on_restart`` and ``requeue_max_age_minutes``
    settings to decide whether and which interrupted jobs to revive.
    Committed pending capacity waits and their pending followers are
    restored independently: no active work was interrupted. Revived jobs
    keep their original ID and ``created_at`` and are started via the
    normal async path.
    """
    try:
        settings = settings_manager.get_settings_manager(config_dir)
        auto_requeue_enabled = parse_bool(settings.get("auto_requeue_on_restart", True), True)
        job_manager = get_job_manager()
        waiting = job_manager.restore_capacity_waits()
        paused = settings.processing_paused
        if not auto_requeue_enabled:
            logger.info("Auto-requeue on restart is disabled")
            _fail_unrevived_own_runner_jobs()
            _fail_unrevived_preview_jobs()
            revived = list(waiting)
        else:
            # The normal start path honors global and per-job holds. A pause
            # remains intent across restarts; restoring a watcher cannot clear it.
            max_age = int(settings.get("requeue_max_age_minutes", 720))
            revived = [
                *waiting,
                *job_manager.requeue_interrupted_jobs(max_age_minutes=max_age, processing_paused=paused),
            ]
            # Keep followers with the preview jobs retained by recovery or an
            # existing pause, regardless of their own age.
            kept = {job.id for job in revived}
            if paused:
                kept |= {
                    job.id
                    for job in job_manager.unrevived_interrupted_jobs()
                    if job.kind == JOB_KIND_PREVIEWS and job.status is JobStatus.PENDING
                }
            revived = [*revived, *job_manager.requeue_interrupted_followers(kept)]
            _fail_unrevived_own_runner_jobs()
            if not paused:
                # Old requests held by a global pause remain queued until Resume.
                _fail_unrevived_preview_jobs()

        if not revived:
            return

        from ..jobs.admission import finish_admission, prepare_admissions
        from ..jobs.start import start_job_async

        prepare_admissions(job_manager, revived)

        for job in revived:
            try:
                start_job_async(job.id, job.config)
            except Exception:
                finish_admission(job.id, None)
                logger.exception("Could not launch recovered job {}; keeping the remaining queue available", job.id)

        if paused:
            logger.info(
                "Revived {} interrupted job(s) on startup: held PENDING (processing is paused)",
                len(revived),
            )
        else:
            logger.info("Revived {} interrupted job(s) on startup", len(revived))
    except Exception as e:
        logger.warning(
            "Could not resume jobs that were running when the app last shut down ({}: {}). "
            "Those jobs are still recorded in the database but won't restart automatically: "
            "you can re-run them manually from the Dashboard when ready.",
            type(e).__name__,
            e,
        )


def _log_build_provenance() -> None:
    """Log the running build's branch / SHA / build date at INFO.

    Designed to make tag-drift incidents grep-able from `docker logs`. The
    Dockerfile writes /app/build_info.json (preferred) and also exposes
    GIT_BRANCH / GIT_SHA / BUILD_DATE env vars (fallback). Either source is
    fine; the file wins when both are present so a re-tagged image can't
    inherit env from elsewhere.
    """
    branch = sha = built = "unknown"
    try:
        with open("/app/build_info.json") as f:
            info = json.load(f) or {}
            branch = info.get("branch") or branch
            sha = info.get("sha") or sha
            built = info.get("built") or built
    except (OSError, ValueError):
        branch = os.environ.get("GIT_BRANCH") or branch
        sha = os.environ.get("GIT_SHA") or sha
        built = os.environ.get("BUILD_DATE") or built
    logger.info("Build: {} @ {}, built {}", branch, sha, built)


_CSRF_REFUSED_MESSAGE = (
    "This page's security token is missing or out of date. Reload the page and try again. "
    "Scripts: send the access token in an Authorization: Bearer or X-Auth-Token header instead."
)


def _install_csrf_protection(app: Flask) -> None:
    """Require a CSRF token on every state-changing request that relies on the browser session.

    A signed-in browser sends its session cookie with any request to this app, including one a page on another
    site makes it send. The token (the ``csrf-token`` meta tag, or the login form's hidden field) proves the request
    came from one of this app's own pages. Two kinds of request don't use the session, so need no token: one with a
    valid API token header (a script), and a route that checks its own credential on every call (a webhook receiver,
    a node's).

    A browser request that says it came from another origin (``Sec-Fetch-Site``, which pages can't set or fake) is
    refused even with a token: another app on this host (a different port is the same site for cookies) could have
    read one. Older browsers and scripts send no such header, and the token alone decides.

    Args:
        app: The app.
    """
    from .auth import check_token_headers, is_authenticated, is_cross_site_request

    @app.before_request
    def _require_csrf_for_browser_requests():
        if request.path == "/api/settings/full-backup/restore" and is_authenticated():
            # Checking the CSRF token reads the upload's form, which the 1 MiB cap above would refuse. Only a signed-in
            # browser gets the higher cap, so nobody else can make this app read a large body.
            from .config_backup import MAX_UPLOAD_BYTES

            if (request.content_length or 0) > MAX_UPLOAD_BYTES:
                abort(413)
            request.max_content_length = MAX_UPLOAD_BYTES
        if not app.config["WTF_CSRF_ENABLED"] or request.method not in app.config["WTF_CSRF_METHODS"]:
            return
        # First: a receiver's token header holds its webhook secret, and a node sends its code or key. Neither is a
        # wrong access token.
        if getattr(app.view_functions.get(request.endpoint), "checks_own_credential", False):
            return
        if check_token_headers():
            return
        if is_cross_site_request():
            raise CSRFError(
                f"The request came from another site (Sec-Fetch-Site: {request.headers['Sec-Fetch-Site']})."
            )
        csrf.protect()

    @app.errorhandler(CSRFError)
    def _csrf_refused(error: CSRFError):
        logger.info("Refused {} {}: {}", request.method, request.path, error.description)
        sent_api_token = request.headers.get("X-Auth-Token", "").strip() or request.headers.get(
            "Authorization", ""
        ).startswith("Bearer ")
        if sent_api_token:
            # A script with a wrong token: the same answer the route's own auth check gives.
            return jsonify({"error": "Authentication required"}), 401
        if request.endpoint == "main.login":
            return render_template("login.html", page_expired=True), 400
        if request.endpoint == "main.choose_token":
            expired = "This page expired. Type the token again. If this keeps happening, allow cookies for this site."
            return render_template("choose_token.html", error=expired), 400
        if request.endpoint == "main.logout":
            # A Logout button on a page older than this session: the confirm page carries a fresh token.
            return redirect(url_for("main.logout"))
        return jsonify({"error": _CSRF_REFUSED_MESSAGE}), 400


def _install_error_answers(app: Flask) -> None:
    """Answer an error the framework raises under /api with the JSON shape the routes use, ``{"error": message}``.

    An unhandled exception arrives here as a 500, after Flask has logged its traceback. Pages keep their HTML answers.
    A refused CSRF token has its own handler (:func:`_install_csrf_protection`).

    Args:
        app: The app.
    """

    @app.errorhandler(HTTPException)
    def _http_error(error: HTTPException):
        if error.code == 429 and request.endpoint == "main.login":
            return render_template("login.html", rate_limited=True), 429
        if not request.path.startswith("/api/"):
            return error
        if error.code == 500:
            message = "This app hit an internal error. Its log has the details."
        elif error.code == 429:
            message = f"Too many requests: the limit is {error.description}. Try again later."
        else:
            message = error.description or error.name
        # The error's own response has the headers that go with it, such as Allow on a 405.
        response = error.get_response()
        response.data = jsonify({"error": message}).data
        response.mimetype = "application/json"
        return response


# The pages a browser needs before a server is saved.
_PAGES_BEFORE_SETUP = frozenset({"main.login", "main.logout", "main.choose_token", "main.setup_wizard"})


def _install_setup_redirect(app: Flask) -> None:
    """Send a signed-in browser from any page to the setup wizard until a server is saved.

    Pages only: a script or a page's own request to /api would get the wizard's HTML in place of JSON.

    Args:
        app: The app.
    """
    from .auth import is_authenticated

    @app.before_request
    def _redirect_to_setup() -> BaseResponse | None:
        if request.blueprint != "main" or request.endpoint in _PAGES_BEFORE_SETUP or not is_authenticated():
            return None
        settings = settings_manager.get_settings_manager()
        if settings.is_setup_complete() or settings.is_configured():
            return None
        return redirect(url_for("main.setup_wizard"))


def _configure_app(app: Flask, config_dir: str) -> None:
    """The session, CSRF, request size and reverse-proxy settings."""
    app.config["SECRET_KEY"] = get_or_create_flask_secret(config_dir)
    app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=7)
    # SESSION_COOKIE_SECURE marks the cookie with the Secure flag so the
    # browser only sends it over HTTPS. Set HTTPS=true when deploying
    # behind a TLS-terminating proxy (nginx, traefik, Caddy, Cloudflare).
    # Defaults to False to keep plain-HTTP LAN deployments working.
    https_secure = os.environ.get("HTTPS", "false").lower() in ("true", "1", "yes", "on")
    app.config["SESSION_COOKIE_SECURE"] = https_secure
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    app.session_interface = BrowserSessions(
        EndedSessions(os.path.join(config_dir, ENDED_SESSIONS_FILE), app.permanent_session_lifetime.total_seconds())
    )
    app.config["CONFIG_DIR"] = config_dir
    # Identifies this running app to Add node, which refuses its own address (protocol.APP_INSTANCE_HEADER).
    app.config["APP_INSTANCE_ID"] = secrets.token_hex(8)
    # Flask-WTF's own check can't tell a script's API token from a browser session, so
    # _require_csrf_for_browser_requests (below) runs the check instead.
    app.config["WTF_CSRF_CHECK_DEFAULT"] = False
    # A dashboard tab stays open for days; the default one-hour token lifetime would make every button in it fail
    # after an hour. The token is tied to the session, which has its own lifetime.
    app.config["WTF_CSRF_TIME_LIMIT"] = None
    # The strict HTTPS check also demands a Referer matching the Host the app sees, which refuses every button behind
    # a reverse proxy that doesn't pass the original Host on. The session-bound token is the protection that counts.
    app.config["WTF_CSRF_SSL_STRICT"] = False
    # Cap inbound request bodies to 1 MiB. Webhook payloads from
    # Plex/Emby/Jellyfin/Sonarr/Radarr are kilobytes at most; anything
    # larger is either misconfiguration or a DoS attempt. Flask returns
    # 413 Payload Too Large automatically when this is exceeded.
    app.config["MAX_CONTENT_LENGTH"] = 1 * 1024 * 1024

    # Trust reverse-proxy headers (X-Forwarded-For, X-Forwarded-Proto, X-Forwarded-Host)
    # so request.scheme and request.remote_addr are correct behind nginx/traefik/etc.
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)  # type: ignore[method-assign]  # Werkzeug-documented WSGI wrapping idiom


def _init_extensions(app: Flask) -> None:
    """CORS, CSRF and SocketIO for the origins ``CORS_ORIGINS`` names."""
    cors_origins, cors_is_default_wildcard = get_cors_origins()
    if cors_is_default_wildcard:
        logger.warning(
            "CORS is allowing all origins ('*'): fine for LAN-only deployments, "
            "but set CORS_ORIGINS=http://your-host:8080 (comma-separated for "
            "multiple) when the web UI is reachable from the public internet."
        )

    # An answer to a request with cookies stays unreadable to every other origin, because credentials aren't allowed
    # here, and changes need the CSRF token.
    if cors_origins:
        CORS(app, origins=cors_origins)

    csrf.init_app(app)

    # Threading mode + polling-only transport. The two design constraints:
    #   1. Eventlet/gevent monkey-patches threading.Thread into green threads
    #      and breaks worker.py subprocess.* calls (GitHub #154).
    #   2. With async_mode="threading", every WebSocket connection pins one
    #      gunicorn thread for its lifetime. Page refreshes leave CLOSE_WAIT
    #      sockets that exhaust the thread pool — the entire UI then
    #      freezes and Pause/Refresh fetches fail with "Failed to fetch".
    # HTTP long-polling sidesteps both: short-lived requests release threads
    # naturally; dead clients simply stop polling. allow_upgrades=False
    # keeps a polling client from being offered a WebSocket, transports
    # refuses one that asks for it straight away, and guard_live_updates
    # one that asks for it in the middle. See
    # commit 59d862a for the original validation; the setting was lost in
    # the plex_generate_previews → media_preview_generator rename.
    socketio.init_app(
        app,
        async_mode="threading",
        # Socket.IO lets each origin it allows use the browser's cookies, so "*" would let any page the user opens on
        # this host (another port is the same site) read the live jobs and logs. [] sends no CORS headers, and doesn't
        # refuse the app's own page behind a proxy that rewrites Host, as the default would.
        cors_allowed_origins=[] if cors_origins == "*" else cors_origins,
        ping_timeout=20,
        ping_interval=10,
        allow_upgrades=False,
        transports=["polling"],
    )
    guard_live_updates(app)


def _load_settings(config_dir: str) -> "SettingsManager":
    """The settings manager for ``config_dir``, migrated to this version."""

    sm = settings_manager.get_settings_manager(config_dir)

    from ..upgrade import run_migrations

    run_migrations(sm)

    # An install set up by environment variables or by hand has no flag. Saved here, so deleting its last server
    # can't open the app to anyone.
    if not sm.load_failed and not sm.get("setup_complete") and sm.is_setup_complete():
        sm.set("setup_complete", True)

    try:
        from ..results_versions.state import sync_versions

        sync_versions()
    except Exception as exc:
        logger.warning("Couldn't record the results versions: {}", exc)
    return sm


def _start_logging(sm: "SettingsManager") -> None:
    """Log as the settings ask, with the lines also sent to the Logs page."""
    # Create the SocketIO log broadcaster so the live /logs page can stream
    # log messages in real time.  Must be registered before setup_logging().
    from ..logging_config import (
        SocketIOLogBroadcaster,
        set_log_broadcaster,
        setup_logging,
    )

    set_log_broadcaster(SocketIOLogBroadcaster(socketio))

    setup_logging(
        log_level=sm.get("log_level", "INFO"),
        rotation=sm.get("log_rotation_size", "10 MB"),
        retention=sm.get("log_retention_count", 5),
    )

    # Silence Werkzeug's per-request HTTP logs (method, path, status) to avoid log noise.
    # Real errors from Werkzeug still log at WARNING+.
    logging.getLogger("werkzeug").setLevel(logging.WARNING)
    # A browser tab left open across a restart reconnects with a session id the new process never issued; engine.io
    # logs the first one at ERROR. The tab simply reconnects, so it's dropped here; other engine.io errors still log.
    logging.getLogger("engineio.server").addFilter(lambda record: not record.getMessage().startswith("Invalid session"))


def _register_routes(app: Flask) -> None:
    """The pages, the API, the webhooks and everything that runs around a request."""
    # Importing webhook_router registers its routes onto webhooks_bp.
    # Side-effect import is intentional and matches the pattern routes/__init__.py
    # uses for its sub-modules.
    from . import webhook_router  # noqa: F401  (module side effects)
    from .routes import api, limiter, main, register_socketio_handlers
    from .webhook_history import load_history_from_disk
    from .webhooks import webhooks_bp

    app.register_blueprint(main)
    app.register_blueprint(api)
    app.register_blueprint(webhooks_bp)

    @app.context_processor
    def _inject_navbar_version() -> dict:
        from .system_info import navbar_version_info

        return {"navbar_version": navbar_version_info()}

    @app.context_processor
    def _inject_plex_requirements() -> dict[str, str]:
        from ..plex_db.errors import MIN_PMS_LABEL
        from ..plex_db.remote import MIN_AGENT_VERSION

        return {
            "plex_min_version": MIN_PMS_LABEL,
            "plex_db_node_version": MIN_AGENT_VERSION,
        }

    load_history_from_disk()

    _install_csrf_protection(app)

    limiter.init_app(app)

    _install_error_answers(app)

    register_socketio_handlers(socketio)

    _install_setup_redirect(app)

    @app.after_request
    def set_security_headers(response):
        """Add standard security headers to every response."""
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault(APP_INSTANCE_HEADER, app.config["APP_INSTANCE_ID"])
        return response


def create_app(config_dir: str | None = None) -> Flask:
    """Create and configure the Flask application.

    Args:
        config_dir: Configuration directory path (default: /config or CONFIG_DIR env)

    Returns:
        Configured Flask application

    """
    _log_build_provenance()
    validate_proxy_auth_config()
    validate_timezone_setting()

    if config_dir is None:
        config_dir = get_config_dir()

    # Preflight the config directory FIRST so a read-only / wrong-owner
    # /config surfaces as one clear log line at boot (issue #278) instead of
    # a flood of per-item "attempt to write a readonly database" failures.
    # The dashboard reads the same probe via /api/system/config-health to
    # render a banner; scan + schedule creation refuse to start when it fails.
    from .config_health import log_config_health

    log_config_health(config_dir)

    # Create Flask app
    app = Flask(__name__, template_folder="templates", static_folder="static")

    _configure_app(app, config_dir)
    _init_extensions(app)

    sm = _load_settings(config_dir)
    _start_logging(sm)

    # Initialize job manager with SocketIO
    job_manager = get_job_manager(config_dir=config_dir, socketio=socketio)
    on_shutdown(job_manager.write_liveness, name="job manager liveness")

    # Initialize schedule manager
    schedule_manager = get_schedule_manager(config_dir=config_dir)

    # Set up scheduled job callback (uses module-level function for pickling)
    schedule_manager.set_run_job_callback(run_scheduled_job)

    # Apply the Pause schedule at startup: it registers the recheck job that keeps processing paused during its
    # windows, and pauses at once when the restart lands inside one rather than at the next recheck.
    try:
        # Applying settings recomputes only quiet-hours ownership, preserving
        # an independent manual hold and correcting missed boundaries.
        schedule_manager.apply_quiet_hours(sm.get("quiet_hours") or {}, drain=False)
    except Exception:
        logger.exception("Could not apply the Pause schedule on startup")

    _register_routes(app)

    # Auto-requeue jobs that were interrupted by the server restart. Kept ahead of schedule ticks; leftover Intro &
    # Credits jobs that aren't revived are settled by fail_unrevived_interrupted_jobs, so no tick skips on them.
    _requeue_interrupted_on_startup(config_dir)

    # Start scheduler
    schedule_manager.start()

    # Shut the scheduler down as the process stops, so no schedule starts or pauses a job in its last seconds and no
    # orphaned threads linger after gunicorn/Flask stops. Call scheduler.shutdown() directly instead of
    # schedule_manager.stop() to avoid logger.info() writing to a closed stream when this runs at exit.
    def _shutdown_scheduler() -> None:
        try:
            if schedule_manager.scheduler.running:
                schedule_manager.scheduler.shutdown(wait=False)
        except Exception:
            logger.opt(exception=True).debug("Scheduler shutdown error during exit")

    on_shutdown(_shutdown_scheduler, name="scheduler")

    _start_node_registry()
    start_memory_trim()
    _start_plex_webhook_secret_move()

    # Log token on startup
    log_token_on_startup()

    # After _requeue_interrupted_on_startup, which makes the retries these chains depend on pending again.
    _resume_interrupted_retry_chains_on_startup()

    # Surface stale/unmounted media volumes loudly at boot rather than
    # letting them masquerade as per-file "missing on disk" failures.
    try:
        _warn_unhealthy_media_mounts(get_media_servers_from_settings(config_dir))
    except Exception as exc:  # never block startup on a health probe
        logger.debug("media-mount health probe skipped: {}", exc)

    # Pre-warm GPU and version caches in background threads so the first
    # page load doesn't block on GPU detection or GitHub API calls.
    _prewarm_caches()

    logger.info("Flask app created with config_dir: {}", config_dir)

    return app


# Dev helper binds to all interfaces so Docker / LAN access works;
# production uses gunicorn via wrapper.sh.
def run_server(host: str = "0.0.0.0", port: int = 8080, debug: bool = False):  # nosec B104
    """Run the web server with SocketIO.

    In production (Docker), use gunicorn via ``wrapper.sh`` instead.
    This function is kept for local development and tests.

    Args:
        host: Host to bind to
        port: Port to listen on
        debug: Enable debug mode

    """
    app = create_app()

    logger.info("Starting web server on {}:{}", host, port)
    logger.info("Access the dashboard at: http://{}:{}", host, port)

    socketio.run(
        app,
        host=host,
        port=port,
        debug=debug,
        use_reloader=False,  # Disable reloader to prevent issues with scheduler
        log_output=True,
        allow_unsafe_werkzeug=True,
    )


if __name__ == "__main__":
    run_server(debug=True)
