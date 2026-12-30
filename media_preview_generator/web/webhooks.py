"""Webhook endpoints for Radarr/Sonarr/Custom integration.

Receives JSON POST payloads on media import, delays for the media server(s)
to finish indexing, debounces rapid imports, then triggers a job that
processes only the file path(s) from the payload(s) — no full-library scan.
"""

import base64
from dataclasses import replace
from functools import wraps
from typing import Any, cast

from flask import Blueprint, Response, g, jsonify, request
from loguru import logger

from .auth import api_token_required, tokens_match, validate_token
from .settings_manager import ServerLabels, get_settings_manager, saved_server_labels
from .sign_in_limits import WEBHOOKS, check_credentials
from .webhook_arr import (
    ArrEvent,
    Grouping,
    Resolution,
    as_dict,
    format_plex_title_from_metadata,
    remember_queued_import_files,
    resolve_arr_event,
)
from .webhook_batching import (
    create_vendor_webhook_job,
    dedupe_normalised_paths,
    nudge_once_per_folder,
    pending_batch_summaries,
    schedule_webhook_job,
    validate_webhook_delay,
    webhook_title,
)
from .webhook_history import (
    add_history_entry,
    clear_history,
    recent_history,
    record_server_contact,
    summarize_payload,
    url_server_id,
    url_server_labels,
)
from .webhook_plex import (
    classify_plex_event,
    extract_plex_payload,
    plex_url_sender,
    resolve_plex_webhook_paths_and_title,
)

webhooks_bp = Blueprint("webhooks_bp", __name__, url_prefix="/api/webhooks")


def stored_webhook_secret() -> str:
    """The saved webhook secret without surrounding space; "" when none is set.

    Every sender's token is compared stripped, so a secret saved with a stray space must be too.
    """
    return str(get_settings_manager().get("webhook_secret") or "").strip()


def authenticate_webhook(f):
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
                    if basic_pw.strip():
                        candidates.append(("Basic", basic_pw.strip()))
            except (ValueError, UnicodeDecodeError):
                logger.debug("Failed to decode Basic auth header")

        query_token = request.args.get("token", "").strip()
        if query_token:
            candidates.append(("query", query_token))

        if not candidates:
            logger.warning(
                "Webhook from {} rejected: no webhook secret or access token in the request (URL={}, method={}). "
                "Add the webhook secret as either an Authorization Bearer header, an X-Auth-Token header, "
                "or a ?token= query parameter. Plex's webhook UI doesn't allow headers, so use the "
                "?token= form for Plex.",
                request.remote_addr,
                request.path,
                request.method,
            )
            record_server_contact(kwargs.get("server_id"), "rejected", "no webhook secret was sent")
            return jsonify({"error": "Authentication required"}), 401

        webhook_secret = stored_webhook_secret()

        # A ``?server_id=<id>`` on the inbound URL only picks the server the event is routed to. Auth itself uses only
        # the global webhook secret, then falls back to the API auth token.
        # The secret is accepted whatever the limit says. The access token also signs a person in, so it waits out the
        # limit like everywhere else, a secret that equals it included.
        unlimited = webhook_secret and not validate_token(webhook_secret)
        if unlimited and any(tokens_match(token, webhook_secret) for _method, token in candidates):
            return f(*args, **kwargs)
        if check_credentials(lambda: any(validate_token(token) for _method, token in candidates), scope=WEBHOOKS):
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
    decorated_function.checks_own_credential = True
    return decorated_function


def queue_webhook_files(
    source: str,
    found: Resolution,
    *,
    grouping: Grouping,
    server_id: str | None = None,
    server_id_filter: str | None = None,
    delay: int | None = None,
    regenerate: bool = False,
) -> list[str | None]:
    """Queue the files of one delivery: the only way from a webhook to a job.

    Args:
        source: The sender.
        found: The files and what the payload says about them.
        grouping: Whether the files join the sender's waiting job or get their own.
        server_id: The server the delivery is from or its URL names. With ``PER_FILE`` it defaults to the server
            the file's item id is for.
        server_id_filter: ``PER_FILE`` only: the one server to publish to.
        delay: The URL's ``delay``, else the saved one applies.
        regenerate: ``PER_FILE`` only: extract again even if the preview is current.

    Returns:
        ``BATCHED``: the paths that joined a job. ``PER_FILE``: one entry per job asked for, as
        :func:`create_vendor_webhook_job` returns it.
    """
    if grouping is Grouping.BATCHED:
        queued: list[str | None] = []
        for path, _hints in found.files:
            options: dict[str, Any] = {"server_id": server_id} if server_id else {}
            if delay is not None:
                options["delay"] = delay
            if path in found.file_ids:
                options["file_id"] = found.file_ids[path]
            if found.deleted_paths:
                options["deleted_paths"] = found.deleted_paths
            if schedule_webhook_job(source, found.title, path, **options):
                queued.append(path)
        if queued:
            nudge_once_per_folder(cast(list[str], queued), source, server_id)
    else:
        queued = [
            create_vendor_webhook_job(
                source=source,
                canonical_path=path,
                item_id_by_server=hints,
                server_id=server_id_filter or server_id or next(iter(hints), None),
                server_id_filter=server_id_filter,
                regenerate=regenerate,
                delay=delay,
                title=found.title,
                deleted_paths=found.deleted_paths,
                extra_files=others,
                file_ids=found.file_ids,
            )
            for (path, hints), *others in ([found.files] if found.one_job else [[file] for file in found.files])
        ]
    if found.arr_event is not None:
        remember_queued_import_files(source, server_id_filter or server_id, found.arr_event)
    return queued


def _ignore_no_path_response(source: str, label: str, title: str, data: dict):
    """Record and answer a Radarr/Sonarr "Download" payload that carried no file path."""
    logger.debug("Webhook: {} payload had no extractable file path. Structure: {}", label, summarize_payload(data))
    add_history_entry(source, "Download", title, "ignored_no_path", **url_server_labels())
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
        add_history_entry(source, "Test", "", "test", **url_server_labels())
        return data, event_type, jsonify({"success": True, "message": f"{label} webhook configured successfully"})

    if not get_settings_manager().get("webhook_enabled", True):
        add_history_entry(source, event_type or unnamed_event, "", "disabled", **url_server_labels())
        logger.info("Webhook: {} event '{}' ignored (webhooks disabled)", label, event_type)
        return data, event_type, jsonify({"success": True, "message": "Webhooks disabled"})

    return data, event_type, None


def _ignore_event_response(source: str, label: str, event_type: str):
    """Record and answer a Radarr/Sonarr event that announces no imported file."""
    add_history_entry(source, event_type, "", "ignored", **url_server_labels())
    logger.info("Webhook: {} event '{}' ignored", label, event_type)
    return jsonify({"success": True, "message": f"Ignored event: {event_type}"})


def _not_queued_response(title: str):
    """Answer a webhook that queued nothing: a recent duplicate, or no job to make (history says which, the log why)."""
    message = f"No job created for '{title}': a recent webhook already started one, or no feature is on for its library. See Webhook activity."
    return jsonify({"success": True, "message": message}), 200


def _queued_response(
    source: str, event_type: str, title: str, labels: ServerLabels, message: str | None = None
) -> tuple[Response, int]:
    """List a delivery that joined a job and answer it."""
    add_history_entry(source, event_type, title, "queued", **labels)
    return jsonify({"success": True, "message": message or f"Job created for '{title}'"}), 202


def _receive_arr(source: str, label: str, advice: str):
    """Receive a Radarr, Sonarr or Sportarr delivery on its own URL."""
    data, event_type, response = _open_delivery(source, label, advice)
    if response is not None:
        return response

    server_id = url_server_id()
    found = resolve_arr_event(source, data, server_id)
    event = cast(ArrEvent, found.arr_event)
    if not event.about_new_file:
        return _ignore_event_response(source, label, event_type)

    title = event.title if event.titled or not event.paths else webhook_title(None, event.paths[0])
    # A single import with no path still goes to the queue, which logs what the sender's template is missing.
    files = found.files if event.paths else [("", {})]
    queued = queue_webhook_files(
        source,
        replace(found, files=files),
        grouping=Grouping.BATCHED,
        server_id=server_id,
        delay=g.webhook_delay,
    )
    if queued:
        message = f"Job created for '{title}' ({len(queued)} file(s))" if event.import_complete else None
        return _queued_response(source, "Download", title, url_server_labels(), message)
    if event.import_complete:
        logger.debug(
            "Webhook from {}: import-complete event for {!r} ignored: its {} file(s) were already queued by their "
            "own import events",
            source,
            title,
            len(event.paths),
        )
        return jsonify({"success": True, "message": f"'{title}': every file already has a job"}), 200
    if not event.paths:
        return _ignore_no_path_response(source, label, title, data)
    return _not_queued_response(title)


@webhooks_bp.route("/radarr", methods=["POST"])
@authenticate_webhook
@validate_webhook_delay
def radarr_webhook():
    """Receive Radarr webhook payloads."""
    return _receive_arr(
        "radarr",
        "Radarr",
        "Make sure Radarr is configured to send JSON (Settings → Connect → your webhook → Method = POST). "
        "If you've added a custom proxy, check it isn't transforming the body.",
    )


def _receive_sonarr_compatible(source: str):
    label = source.title()
    return _receive_arr(
        source,
        label,
        f"Check the {label} Connect webhook is configured for POST with JSON body; if you've added a proxy in front, "
        "confirm it isn't transforming the body.",
    )


@webhooks_bp.route("/sonarr", methods=["POST"])
@authenticate_webhook
@validate_webhook_delay
def sonarr_webhook():
    """Receive Sonarr webhook payloads."""
    return _receive_sonarr_compatible("sonarr")


@webhooks_bp.route("/sportarr", methods=["POST"])
@authenticate_webhook
@validate_webhook_delay
def sportarr_webhook():
    """Receive Sportarr webhook payloads (Sonarr-compatible format)."""
    return _receive_sonarr_compatible("sportarr")


@webhooks_bp.route("/plex", methods=["POST"])
@authenticate_webhook
@validate_webhook_delay
def plex_webhook():
    """Receive native Plex webhook payloads (Plex Pass).

    Plex POSTs ``multipart/form-data`` with a JSON ``payload`` field on
    server events.  We only act on ``library.new`` events; everything
    else (media.play, media.rate, library.on.deck, etc.) is acknowledged
    with 200 so Plex doesn't retry.

    A ``test.ping`` event, sent by hand, returns success without resolving paths or scheduling work, and records a
    "test" history entry so the user can see it landed. ``library.new`` payloads with no Metadata are treated as
    malformed.
    """
    data, parse_error = extract_plex_payload(request)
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

    _event, early = classify_plex_event(data)
    if early is not None:
        return early

    metadata = as_dict(data.get("Metadata"))
    rating_key = metadata.get("ratingKey")

    server_id, another_plex = plex_url_sender(data)
    if another_plex:
        title = format_plex_title_from_metadata(metadata) or str(metadata.get("title", "")).strip() or "Plex item"
        logger.info(
            "Webhook: Plex 'library.new' for {!r} ignored: sent by another Plex server. "
            "If you reinstalled Plex, open the Servers page so the app reads it again.",
            title,
        )
        add_history_entry("plex", "library.new", title, "ignored", **saved_server_labels(server_id))
        return jsonify({"success": True, "message": f"Ignored '{title}': sent by another Plex server"}), 200

    if not rating_key:
        raw_title = str(metadata.get("title", "")).strip() or "Plex item"
        fallback_display = format_plex_title_from_metadata(metadata) or raw_title
        logger.warning(
            "Plex 'library.new' webhook for {!r} arrived without a ratingKey: we can't look the item up. "
            "Plex usually includes this; if you see this often the webhook source may be a third-party tool "
            "sending a stripped-down payload. Payload structure for diagnosis: {}",
            fallback_display,
            summarize_payload(data),
        )
        add_history_entry("plex", "library.new", fallback_display, "ignored_no_path", **saved_server_labels(server_id))
        return jsonify({"success": False, "error": "Missing Metadata.ratingKey"}), 400

    paths, display_title = resolve_plex_webhook_paths_and_title(
        metadata,
        rating_key,
        server_id=server_id,
    )

    if not paths:
        logger.warning(
            "Plex 'library.new' webhook for {!r} (ratingKey={}) had no file paths attached and we "
            "couldn't recover any from a Plex API lookup either. The item won't be processed. "
            "This usually means Plex hasn't finished analysing the file yet: it should fire again "
            "when analysis completes. If it doesn't, trigger a 'Refresh Metadata' on that item in Plex.",
            display_title,
            rating_key,
        )
        add_history_entry("plex", "library.new", display_title, "ignored_no_path", **saved_server_labels(server_id))
        return (
            jsonify(
                {
                    "success": True,
                    "message": (f"No file paths found for '{display_title}' (ratingKey={rating_key})"),
                }
            ),
            200,
        )

    # A show or season add resolves to all its episodes (PlexServer.webhook_item_files).
    found = Resolution(files=[(path, {}) for path in paths], title=display_title)
    if queue_webhook_files("plex", found, grouping=Grouping.BATCHED, server_id=server_id, delay=g.webhook_delay):
        return _queued_response("plex", "library.new", display_title, saved_server_labels(server_id))
    return _not_queued_response(display_title)


@webhooks_bp.route("/custom", methods=["POST"])
@authenticate_webhook
@validate_webhook_delay
def custom_webhook():
    """Receive custom webhook payloads (e.g. from Tdarr, scripts, or other tools).

    Expected JSON body:
        file_path  (str):        Single file path to process.
        file_paths (list[str]):  Multiple file paths to process.
        title      (str, opt):   Display label for history/jobs (without one, each file's own name).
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
        logger.debug("Webhook: Custom payload had no extractable file path. Structure: {}", summarize_payload(data))
        add_history_entry("custom", "Custom", "", "ignored_no_path", **url_server_labels())
        return (
            jsonify(
                {
                    "success": False,
                    "error": "Payload must include 'file_path' (string) or 'file_paths' (array of strings)",
                }
            ),
            400,
        )

    sent_title = str(data.get("title", "")).strip()
    title = webhook_title(sent_title, paths[0])

    queued = queue_webhook_files(
        "custom",
        # Without a title each job is named after its own file, not after the delivery's first.
        Resolution(files=[(path, {}) for path in paths], title=sent_title or None),
        grouping=Grouping.BATCHED,
        server_id=url_server_id(),
        delay=g.webhook_delay,
    )
    if not queued:
        return _not_queued_response(title)
    noun = "file" if len(queued) == 1 else "files"
    return _queued_response("custom", "Custom", title, url_server_labels(), f"Job created for {len(queued)} {noun}")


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

    return dedupe_normalised_paths(raw_paths)


@webhooks_bp.route("/history")
@api_token_required
def get_webhook_history():
    """Return recent webhook events (newest first)."""
    return jsonify({"events": recent_history()})


@webhooks_bp.route("/history", methods=["DELETE"])
@api_token_required
def clear_webhook_history():
    """Clear all webhook history (memory and disk)."""
    clear_history()
    return jsonify({"success": True})


@webhooks_bp.route("/pending")
@api_token_required
def get_pending_webhooks():
    """Return waiting webhook jobs and debounce batches with countdown info."""
    return jsonify({"pending": pending_batch_summaries()})
