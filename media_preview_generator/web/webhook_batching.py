"""Webhooks that are waiting: batches, their timers, duplicate detection and the job each becomes."""

import os
import re
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from functools import wraps
from typing import Any, cast

from flask import g, jsonify, request
from loguru import logger

from ..config.limits import SETTING_INT_RANGES
from ..jobs.join_delay import MAX_JOIN_WAIT_S, joined_start_in_s, max_join_wait_s
from ..markers.external_ids import EPISODE_CODE_RE
from ..processing.retry_queue import retry_policy
from ..servers.ownership import find_library_matches, find_owning_servers, webhook_path_candidates
from ..shutdown import is_shutting_down
from ..utils import normalise_server_path, parse_utc
from .job_models import Job, JobStatus, incoming_job_priority
from .job_start import fail_unstarted_job
from .jobs import get_job_manager
from .settings_manager import ServerLabels, get_settings_manager, saved_server_labels
from .webhook_history import add_history_entry

_MIN_WEBHOOK_DELAY_SECONDS, _MAX_WEBHOOK_DELAY_SECONDS = SETTING_INT_RANGES["webhook_delay"]

# Debounce timers and payload batches keyed by source and optional server id.
_pending_timers: dict[str, threading.Timer] = {}
_pending_batches: dict[str, dict[str, Any]] = {}
pending_lock = threading.RLock()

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
# Without a cap a steady stream of imports held its batch until the stream stopped (342 files waited 55 minutes in one
# job).
_WEBHOOK_BATCH_MAX_WAIT_SECONDS = MAX_JOIN_WAIT_S


def reset_webhook_debounce() -> None:
    """Test-only: cancel pending debounce Timers + wipe debounce state.

    Called by ``/api/__test/reset`` so a session-scoped Flask subprocess
    can be reused across e2e tests without one test's in-flight webhook
    state contaminating the next. The module-level state must go together:

    * ``_pending_timers`` — ``threading.Timer`` instances scheduled by
      ``schedule_webhook_job``. If left running, a Timer scheduled by
      one test's webhook fires later inside the next test's JobManager.
    * ``_pending_batches`` — the payload-aggregation dict keyed by
      debounce source. Even if the Timer is cancelled, a surviving
      batch entry makes the next ``schedule_webhook_job`` call for
      the same source ATTACH to the orphan batch instead of starting
      a fresh one — and that batch has no live Timer to fire it.
    * ``_recent_dispatches`` and ``_import_file_events`` — the dedup
      tables. Without clearing, a later test's webhook for the same
      file is dropped as a duplicate.

    All of it lives under ``pending_lock``; cancel + clear atomically.
    Caller must already hold ``MPG_TEST_RESET=1`` gate.
    """
    with pending_lock:
        for timer in _pending_timers.values():
            timer.cancel()
        _pending_timers.clear()
        _pending_batches.clear()
        _recent_dispatches.clear()
        _import_file_events.clear()


def _debounce_key(source: str, server_id: str | None = None) -> str:
    """Build a stable debounce key — separate batches per (source, server_id)
    so a Radarr → Plex import never gets bundled with a Radarr → Emby import.
    """
    if server_id:
        return f"{source}::{server_id}"
    return source


def resolve_webhook_server_context(server_id: str | None) -> tuple[str | None, str | None, str | None]:
    """Look up a configured server by id and return ``(id, name, type)``.

    Used by webhook handlers when the inbound URL carries ``?server_id=<id>``.
    Returns (None, None, None) when the id is missing or unknown — the job is
    then treated as "all owning servers" (legacy behaviour).
    """
    labels = saved_server_labels(server_id)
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


def _webhook_servers(path: str, pin: str | None) -> tuple[list, list[str]]:
    """The servers a webhook's file counts on (only the pinned one, when pinned) and the file's local path forms."""
    from ..servers.registry import saved_server_configs

    configs = saved_server_configs(get_settings_manager().get("media_servers"))
    servers = [cfg for cfg in configs if cfg.id == pin] if pin else configs
    return servers, webhook_path_candidates(path, configs)


def previews_wanted(path: str, pin: str | None) -> bool:
    """Whether a webhook's file gets a preview job: Previews is on for a library that holds it.

    Args:
        path: The file path the webhook reported.
        pin: The server the previews would publish to; None = every server.
    """

    servers, candidates = _webhook_servers(path, pin)
    return any(find_owning_servers(candidate, servers) for candidate in candidates)


def why_no_job(path: str, pin: str | None) -> str:
    """Why a webhook's file got no job at all: every feature is off for its library, or no library holds it."""
    from ..jobs.orchestrator import build_path_mapping_mismatch_hints

    servers, candidates = _webhook_servers(path, pin)
    if any(find_library_matches(candidate, servers) for candidate in candidates):
        return "Previews, Intro & Credits, loudness analysis and voice activity are all off for its library"
    hint = build_path_mapping_mismatch_hints([path], servers).get(path)
    return f"no library on your servers holds {path}" + (f". {hint}" if hint else "")


def queue_webhook_jobs(
    source: str,
    paths: list[str],
    pin: str | None,
    delay: int,
    item_id_hints: dict[str, dict[str, str]] | None = None,
    *,
    title: str,
) -> list[str]:
    """Queue the webhook's Intro & Credits, loudness and voice activity jobs, each only where it is on for the files.

    ``title`` is what the webhook calls the file, as on its preview job. It is dropped when ``paths`` lists several. A
    batching address calls this once per file, each with the delivery's title.
    """
    from ..markers.triggers import submit_webhook_jobs

    return submit_webhook_jobs(
        paths=paths,
        source=source,
        pin=pin,
        item_id_hints=item_id_hints,
        title=title if len(paths) == 1 else None,
        delay_s=delay,
    )


def check_and_record_dedup(source: str, server_id: str | None, canonical_path: str, file_id: str = "") -> int | None:
    """Return None if this dispatch is fresh (and record it); seconds-ago if dup.

    Shared by ``schedule_webhook_job`` (Sonarr/Radarr/Custom debounced
    path) and ``create_vendor_webhook_job`` (Plex/Emby/Jellyfin immediate
    path) so both flows use the same dedup semantics:

    * Same ``(source, server_id, path, file_id)`` seen within ``_RECENT_DISPATCH_TTL_SECONDS``
      → return age in seconds (caller drops the webhook).
    * Else → record the entry under ``now`` and return None. A caller whose
      Job creation then fails must undo it with ``forget_dispatch``, or the
      sender's retry would be dropped as a duplicate.
    * Expired entries are evicted opportunistically so the table stays
      bounded on long-running installs.

    Cross-source dispatches (Plex's ``library.new`` + Sonarr's import
    webhook for the same file) are *intentionally* allowed to create
    separate Jobs — they represent different events.

    Caller must hold ``pending_lock``.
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


def forget_dispatch(source: str, server_id: str | None, canonical_path: str, file_id: str = "") -> None:
    """Undo ``check_and_record_dedup`` after a failed Job creation. Caller must hold ``pending_lock``."""
    _recent_dispatches.pop((source, server_id or "", canonical_path, file_id), None)


def was_recently_dispatched(source: str, server_id: str | None, canonical_path: str, file_id: str = "") -> bool:
    """Whether ``check_and_record_dedup`` saw this ``(source, server_id, path, file_id)`` within the TTL, without
    recording it.

    Caller must hold ``pending_lock``.
    """
    last = _recent_dispatches.get((source, server_id or "", canonical_path, file_id))
    return last is not None and datetime.now(UTC).timestamp() - last < _RECENT_DISPATCH_TTL_SECONDS


def remember_import_file_event(source: str, server_id: str | None, download_id: str, path: str) -> None:
    """Record that a per-file import event of this download reported ``path`` (already normalised).

    Expired entries are evicted in the same pass. Caller must hold ``pending_lock``.
    """
    now_ts = datetime.now(UTC).timestamp()
    expired = [k for k, ts in _import_file_events.items() if now_ts - ts >= _IMPORT_FILE_EVENT_TTL_SECONDS]
    for k in expired:
        _import_file_events.pop(k, None)
    _import_file_events[(source, server_id or "", download_id, path)] = now_ts


def reported_by_import_file_event(source: str, server_id: str | None, download_id: str, path: str) -> bool:
    """Whether a per-file import event of this download reported ``path`` within the last few hours.

    Caller must hold ``pending_lock``.
    """
    seen = _import_file_events.get((source, server_id or "", download_id, path))
    return seen is not None and datetime.now(UTC).timestamp() - seen < _IMPORT_FILE_EVENT_TTL_SECONDS


def dedupe_normalised_paths(paths: list[str]) -> list[str]:
    """Normalise + dedupe a list of paths while preserving first-seen order."""
    seen: set[str] = set()
    out: list[str] = []
    for raw in paths:
        if not raw:
            continue
        normalised = normalise_server_path(raw)
        if not normalised or normalised in seen:
            continue
        seen.add(normalised)
        out.append(normalised)
    return out


_YEAR_RE = re.compile(r"\((19|20)\d{2}\)")


def clean_title_from_basename(basename: str) -> str:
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
    ep_match = EPISODE_CODE_RE.search(stem)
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


def webhook_title(title: str | None, path: str) -> str:
    """What a webhook's file is called on its jobs and in the webhook history: the title sent, else its cleaned name."""
    return (title or "").strip() or clean_title_from_basename(os.path.basename(path))


def summarise_names(paths: list[str]) -> str:
    """The first two basenames, for a log line about a delivery that may list a whole show."""
    return ", ".join([os.path.basename(path) for path in paths[:2]] + (["…"] if len(paths) > 2 else []))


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
    ``(source, server_id, path, file_id)``. Plex repeats ``library.new``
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
            the Jobs UI. Falls back to ``webhook_title`` of the first file.
        delay: Initial wait in seconds; defaults to the global webhook delay.
        deleted_paths: Files an upgrade replaced, whose previews the job cleans up.
        extra_files: Further ``(path, item_id_by_server)`` pairs for the same job, such as the other episodes of a
            show Plex announced as a whole.
        file_ids: The *arr's file id of each path that has one, so a replaced file of the same name is not dropped.
    """
    safe_source = str(source or "vendor").strip().lower() or "vendor"
    files: dict[str, dict[str, str]] = {}
    for raw_path, raw_hints in [(canonical_path, item_id_by_server), *(extra_files or [])]:
        path = normalise_server_path(raw_path)
        if path:
            files.setdefault(path, {str(sid): str(item) for sid, item in (raw_hints or {}).items() if sid and item})
    if not files:
        return None

    b_sid, b_sname, b_stype = resolve_webhook_server_context(server_id)
    server_labels: ServerLabels = {"server_id": b_sid, "server_name": b_sname, "server_type": b_stype}
    ids = file_ids or {}
    with pending_lock:
        ages = {path: check_and_record_dedup(safe_source, server_id, path, ids.get(path, "")) for path in files}
    duplicates = [path for path, age_sec in ages.items() if age_sec is not None]
    if duplicates:
        logger.info(
            "Webhook from {}: dropping {} duplicate file(s) that an earlier webhook already queued "
            "(Plex often repeats library.new after a metadata refresh): {}",
            safe_source,
            len(duplicates),
            summarise_names(duplicates),
        )
    fresh = [path for path, age_sec in ages.items() if age_sec is None]
    if not fresh:
        add_history_entry(safe_source, "Webhook", webhook_title(title, next(iter(files))), "deduped", **server_labels)
        return None

    try:
        # Where the previews would publish (``jobs.worker.resolve_per_item_pin``): the URL's pin, else an Emby or
        # Jellyfin sender alone, else every server.
        previews_pin = server_id_filter or (b_sid if b_stype not in (None, "plex") else None)
        wanted = [path for path in fresh if previews_wanted(path, previews_pin)]
        first = (wanted or fresh)[0]
        basenames = [os.path.basename(path) for path in wanted or fresh]
        # Vendor-webhook callers (Plex/Emby/Jellyfin) don't always pass a payload-derived title, so fall back to a
        # basename-parsed clean title — keeps the Job-Queue Library column readable and consistent with
        # Sonarr/Radarr rows that already get "Show SxxEyy" / "Movie (Year)" from their structured payload.
        library_display = webhook_title(title, first)

        settings = get_settings_manager()
        retry_count, retry_delay = retry_policy(settings)
        delay = effective_webhook_delay(delay)
        hints = {path: files[path] for path in fresh if files[path]} or None

        if not wanted:
            queued = queue_webhook_jobs(safe_source, fresh, server_id_filter, delay, hints, title=library_display)
            if not queued:
                # No job came of it, so a resend (after the settings are fixed, say) is looked at again.
                with pending_lock:
                    for path in fresh:
                        forget_dispatch(safe_source, server_id, path, ids.get(path, ""))
                logger.info(
                    "Webhook from {}: '{}' ignored: {}",
                    safe_source,
                    library_display,
                    why_no_job(first, previews_pin),
                )
            add_history_entry(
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
            # The job runner copies it onto Config.webhook_source (_apply_job_config): a retry job takes its source
            # pill and title from there.
            "source": safe_source,
        }
        if hints:
            # {path: {server_id: item_id}} lets the orchestrator short-circuit Plex resolution and pass hints through.
            overrides["webhook_item_id_hints"] = hints
        if deleted_paths:
            overrides["webhook_deleted_paths"] = dedupe_normalised_paths(deleted_paths)
        if server_id_filter:
            overrides["server_id"] = server_id_filter
        if regenerate:
            overrides["force_generate"] = True

        # Save the complete executable config before the job is visible to recovery.
        # These jobs retain their item hints and one-job-per-version response shape;
        # they do not join the path-only source batches used by dedicated routes.
        from ..jobs.job_messages import file_name_fields

        with pending_lock:
            fire_at = datetime.now(UTC).timestamp() + delay
            job = get_job_manager().create_job(
                library_name=library_display,
                config={
                    **overrides,
                    **file_name_fields(wanted),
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
        with pending_lock:
            for path in fresh:
                forget_dispatch(safe_source, server_id, path, ids.get(path, ""))
        raise
    queue_webhook_jobs(safe_source, fresh, server_id_filter, delay, hints, title=library_display)
    add_history_entry(
        safe_source,
        "Webhook",
        library_display,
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


def validate_webhook_delay(handler: Callable) -> Callable:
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
                if not _MIN_WEBHOOK_DELAY_SECONDS <= delay <= _MAX_WEBHOOK_DELAY_SECONDS:
                    raise ValueError
            except ValueError:
                return (
                    jsonify(
                        {
                            "success": False,
                            "error": (
                                f"delay must be a single integer from {_MIN_WEBHOOK_DELAY_SECONDS} "
                                f"to {_MAX_WEBHOOK_DELAY_SECONDS} seconds"
                            ),
                        }
                    ),
                    400,
                )
            g.webhook_delay = delay
        return handler(*args, **kwargs)

    return decorated


def effective_webhook_delay(delay: int | None) -> int:
    """Resolve the shared initial wait for every webhook ingestion route."""
    if delay is None:
        try:
            delay = int(get_settings_manager().get("webhook_delay", 60))
        except (TypeError, ValueError):
            delay = 60
    return max(_MIN_WEBHOOK_DELAY_SECONDS, min(_MAX_WEBHOOK_DELAY_SECONDS, delay))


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
    with pending_lock:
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
            deadline = parse_utc(job.config["webhook_fire_at"])
            if deadline is None:
                raise ValueError("unreadable webhook_fire_at")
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


def schedule_webhook_job(
    source: str,
    title: str | None,
    file_path: str,
    server_id: str | None = None,
    *,
    deleted_paths: list[str] | None = None,
    delay: int | None = None,
    file_id: str = "",
) -> bool:
    """Schedule a debounced single-file webhook job and batch paths per (source, server_id).

    A payload without a ``title`` gets one read from the file name, as :func:`create_vendor_webhook_job` does.
    ``deleted_paths`` carries the Radarr/Sonarr ``deletedFiles[]`` array
    when this webhook is an upgrade event — they are merged into the
    batch and forwarded to ``process_canonical_path`` so the orphan
    cleanup / deleted-path nudge can fire. ``file_id`` is the *arr's id of the
    file, when the payload has one. The early library refresh is the caller's
    (:func:`queue_webhook_files` sends one per folder).
    """
    safe_source = str(source or "unknown")
    normalized_path = normalise_server_path(file_path)
    safe_title = webhook_title(title, normalized_path or "Unknown")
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
    delay = effective_webhook_delay(delay)
    debounce_key = _debounce_key(safe_source, server_id)
    b_sid, b_sname, b_stype = resolve_webhook_server_context(server_id)

    if not previews_wanted(normalized_path, b_sid):
        with pending_lock:
            age_sec = check_and_record_dedup(safe_source, server_id, normalized_path, file_id)
        if age_sec is not None:
            logger.info(
                "Webhook: {} duplicate of '{}' ignored (already dispatched {}s ago)", safe_source, safe_title, age_sec
            )
            add_history_entry(safe_source, "Download", safe_title, "deduped", **saved_server_labels(b_sid))
            return False
        queued: list[str] = []
        try:
            queued = queue_webhook_jobs(safe_source, [normalized_path], b_sid, delay, title=safe_title)
        finally:
            if not queued:
                # No job came of it, so a resend (after the settings are fixed, say) is looked at again.
                with pending_lock:
                    forget_dispatch(safe_source, server_id, normalized_path, file_id)
        if queued:
            return True
        logger.info("Webhook from {}: '{}' ignored: {}", safe_source, safe_title, why_no_job(normalized_path, b_sid))
        add_history_entry(safe_source, "Download", safe_title, "ignored", **saved_server_labels(b_sid))
        return False

    # NOTE: schedule_webhook_job uses check_and_record_dedup ONLY as a
    # "have I already created a Job for this path very recently?" guard —
    # the entry is recorded immediately, but Sonarr's batching means
    # multiple paths from the same season-pack import will all be debounced
    # into one Job. The dedup catches the same delivery sent again within
    # the TTL; an upgrade has a new file id and gets its own job.
    #
    # Job-at-batch-open: a fresh batch creates the Job inside this lock so
    # the early scan-nudge can attach its log lines to a real Job, not the
    # global loguru sink. Subsequent
    # webhooks merging into the same batch use ``merge_job_config`` /
    # ``update_job_library_name`` to refresh the displayed state.
    with pending_lock:
        job_manager = get_job_manager()
        batch = _pending_batches.get(debounce_key)
        if batch is not None:
            pending_job = job_manager.get_job(batch["job_id"])
            if pending_job is None or pending_job.status is not JobStatus.PENDING:
                _pending_batches.pop(debounce_key)
                timer = _pending_timers.pop(debounce_key, None)
                if timer is not None:
                    timer.cancel()
        age_sec = check_and_record_dedup(safe_source, server_id, normalized_path, file_id)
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
                max_wait = max_join_wait_s(delay, float(batch.get("max_wait", 0)) if batch else 0)
                wait_s = joined_start_in_s(delay, waited_s=elapsed, max_wait_s=max_wait)
                fire_at_ts = now_ts + wait_s
                fire_at_iso = datetime.fromtimestamp(fire_at_ts, tz=UTC).isoformat()

                from ..jobs.job_messages import file_name_fields

                if is_fresh_batch:
                    job_manager = get_job_manager()
                    job = job_manager.create_job(
                        library_name=safe_title,
                        priority=incoming_job_priority(),
                        config={
                            "source": source,
                            **file_name_fields([normalized_path]),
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
                    job_manager.merge_job_config(
                        batch["job_id"],
                        {
                            "source": source,
                            **file_name_fields(batch_paths_sorted),
                            # Persist the full path list (no display-cap) so
                            # a restart-revival still finds every path the
                            # batch had accumulated. See the matching
                            # comment in the fresh-batch branch above.
                            "webhook_paths": batch_paths_sorted,
                            # Persist the new countdown before replacing the timer
                            # below so recovery and the job row share its deadline.
                            "webhook_fire_at": fire_at_iso,
                            "webhook_batch_opened_at": opened_at,
                            "webhook_batch_max_wait": max_wait,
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
            except Exception:
                forget_dispatch(safe_source, server_id, normalized_path, file_id)
                raise

    if dedup_skip:
        logger.info(
            "Webhook: {} duplicate of '{}' ignored (already dispatched {}s ago)", safe_source, safe_title, age_sec
        )
        add_history_entry(safe_source, "Download", safe_title, "deduped", **saved_server_labels(b_sid))
        return False

    queue_webhook_jobs(safe_source, [normalized_path], b_sid, round(wait_s), title=safe_title)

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
            from ..jobs.orchestrator import other_local_forms, resolve_webhook_path_to_canonical
            from ..servers.registry import ServerRegistry

            settings = get_settings_manager()
            media_servers = settings.get("media_servers") or []
            registry = ServerRegistry.from_settings(media_servers)
            configs = registry.configs()
            for webhook_path in (path, *more_paths):
                # Best-effort head-start: the authoritative dispatch pass logs the
                # path-mapping breadcrumb into the job log, so keep this resolution
                # silent to avoid a duplicate per-path line.
                canonical_path, matches = resolve_webhook_path_to_canonical(webhook_path, configs, log_resolution=False)
                # A server that sees the file under another local mount gets its own form of it.
                local_paths = {match.server_id: canonical_path for match in matches}
                covered = {match.server_id for match in find_owning_servers(canonical_path, configs)}
                for form in other_local_forms(webhook_path, canonical_path, configs):
                    for owner in find_owning_servers(form, configs):
                        if owner.server_id not in covered:
                            local_paths[owner.server_id] = form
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
                    local_path = local_paths[match.server_id]
                    try:
                        if server.trigger_refresh(item_id=None, remote_path=local_path):
                            line = f"INFO - Early library refresh sent to {server.name} for {local_path}"
                        else:
                            line = f"INFO - {server.name} couldn't be asked to scan {local_path} ahead of the job"
                        job_manager.add_log(job_id, line)
                    except Exception as exc:
                        job_manager.add_log(
                            job_id,
                            f"WARNING - Early library refresh on {server.name} failed for {local_path}: {exc}",
                        )
                        logger.debug(
                            "Early scan-nudge failed on {} for {}: {}",
                            server.name,
                            local_path,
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
    with pending_lock:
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
        if job is None or job.status is not JobStatus.PENDING:
            return None
        # Keep release and async-start registration under the same lock as resume's
        # pending-state check. The starter re-enters this lock on the same thread.
        return _dispatch_webhook_batch(debounce_key, batch)


# Config keys that only describe the initial wait.
_WAIT_KEYS = (
    "webhook_debounce_pending",
    "webhook_delay_mode",
    "webhook_fire_at",
    "webhook_server_id",
    "webhook_batch_opened_at",
    "webhook_batch_max_wait",
)


def _start_ready_webhook_job(job_id: str, updates: dict | None = None) -> None:
    """Consume initial wait metadata before dispatch or a later paused-job resume.

    Args:
        job_id: The waiting job.
        updates: Config keys to set as it starts; every other key stays as it is now.
    """
    from ..jobs.start import start_job_async

    job_manager = get_job_manager()
    if not job_manager.merge_job_config(job_id, updates or {}, remove=_WAIT_KEYS):
        return
    # Do not create a paused worker that could absorb a concurrent resume call.
    if not get_settings_manager().processing_paused:
        start_job_async(job_id, dict(cast(Job, job_manager.get_job(job_id)).config))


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
            _start_ready_webhook_job(job.id)
            add_history_entry(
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
                "check the recent deliveries on the Webhook activity page.",
                source,
            )
            get_job_manager().complete_job(
                batch["job_id"], error="Couldn't start this webhook job: the webhooks named no file."
            )
            add_history_entry(
                source,
                "Download",
                "",
                "ignored_no_paths",
                job_id=batch["job_id"],
                **saved_server_labels(batch.get("server_id")),
            )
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
        b_sid, b_sname, b_stype = resolve_webhook_server_context(batch_server_id)

        job_manager = get_job_manager()
        job = job_manager.get_job(batch["job_id"])
        if job is None:
            return False
        job_manager.update_job_library_name(job.id, library_display)
        settings = get_settings_manager()
        retry_count, retry_delay = retry_policy(settings)

        # NOTE: dedup entries were already written by
        # ``check_and_record_dedup`` inside ``schedule_webhook_job`` at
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
        from ..jobs.job_messages import file_name_fields

        _start_ready_webhook_job(job.id, {**overrides, **file_name_fields(webhook_paths)})
        add_history_entry(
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
            "The app log has the traceback; if it repeats, please open a GitHub issue "
            "with the recent log lines.",
            source,
            title_label,
        )
        fail_unstarted_job(batch["job_id"], exc)
        add_history_entry(
            source,
            "Download",
            title_label,
            "error",
            job_id=batch["job_id"],
            **saved_server_labels(batch.get("server_id")),
        )
        return False


def nudge_once_per_folder(queued_paths: list[str], source: str, server_id: str | None) -> None:
    """Send one early scan-nudge per folder for the paths just batched (a server scans a folder at a time)."""
    with pending_lock:
        batch = _pending_batches.get(_debounce_key(source, server_id))
        if batch is None:
            return
        job_id = batch["job_id"]
        pin = batch.get("server_id_pin")
        # A file whose library has previews off is queued without joining the batch: nothing to nudge for it.
        batched = [p for p in map(normalise_server_path, queued_paths) if p in batch["file_paths"]]
    first_per_folder = {os.path.dirname(path): path for path in reversed(batched)}
    if first_per_folder:
        first, *others = sorted(first_per_folder.values())
        _kick_early_scan(first, pin, job_id, *others)


def fire_pending_batch_now(debounce_key: str, job_id: str | None = None) -> bool | None:
    """Atomically close a batch now; its processing still runs asynchronously.

    Returns:
        None when no batch was waiting under the key (for ``job_id``); else whether its job was started.
    """
    with pending_lock:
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
    with pending_lock:
        for key, batch in _pending_batches.items():
            if batch.get("job_id") == job_id:
                return key
    return None


def pending_batch_summaries() -> list[dict]:
    """Every batch still waiting, with its countdown, for the pending list."""
    now = datetime.now(UTC).timestamp()
    pending = []
    with pending_lock:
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
    return pending
