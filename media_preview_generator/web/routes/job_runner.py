"""Background job execution for the web interface.

Contains _start_job_async which runs processing jobs in background threads.
Separated from route handlers for clarity -- this is the bridge between
the web layer and the CLI processing pipeline.
"""

import math
import os
import re
import threading
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta

from loguru import logger

from ...job_kinds import JOB_KIND_INTRO_CREDITS, JOB_KIND_LOUDNESS, JOB_KIND_PREVIEWS, JOB_KIND_VOICE
from ...jobs.orchestrator import SUCCESS_OUTCOME_KEYS, count_successes
from ...jobs.parking import JobParked
from ...processing.retry_queue import scaled_backoff_delay
from ...results_versions.registry import REDO_MARKER, redo_scope
from ...results_versions.state import read_state
from ...scan_filters import FILTER_CONFIG_KEYS
from ...shutdown import is_shutting_down
from ..job_gate import format_wait_message, release_slot
from ..jobs import (
    JobLogSink,
    JobStatus,
    WorkerStatus,
    get_job_manager,
    incoming_job_priority,
    parse_priority,
)

_RUNNER_STATE_KEYS = frozenset(
    {"pause_reasons", "paused", "paused_by_schedule", "_paused_by_schedule", "resource_wait", "parked_checkpoint"}
)
_recently_added_creation_lock = threading.RLock()

# The source of a scheduled "Recently added" scan's job: its lookback and libraries are read only from such a job.
RECENTLY_ADDED_JOB_SOURCE = "scheduled_recently_added"

# Tracks job IDs that already have a run_job thread in flight so that
# resume / auto-resume calls during the long library scan don't spawn
# duplicate threads for the same job.
_inflight_jobs: set = set()
_inflight_lock = threading.Lock()

# The only Config attributes a job override may set directly; the other overrides are the named keys the
# override loop in run_job translates itself. Anything else that names a Config attribute (ffmpeg_path,
# plex_token, ...) is ignored, since the saved job config is replayed on every start path.
_CONFIG_ATTRIBUTE_OVERRIDES = frozenset({"regenerate_thumbnails", "sort_by"}) | FILTER_CONFIG_KEYS


def _pins_non_plex_server(media_servers: object, server_id: str) -> bool:
    """Whether ``server_id`` names a configured Emby or Jellyfin server rather than a Plex one.

    Args:
        media_servers: The ``media_servers`` setting.
        server_id: The job's pinned server id.

    Returns:
        True when the pinned entry exists and is not Plex.
    """
    for entry in media_servers if isinstance(media_servers, list) else []:
        if isinstance(entry, dict) and entry.get("id") == server_id:
            return (entry.get("type") or "").lower() != "plex"
    return False


def job_freeze_check(jm, job_id: str):
    """The ``freeze_check`` for a previews job: True while its running files' ffmpeg must stop where it is.

    That is all processing paused or this job paused by its schedule's stop time. A pause by hand lets the running
    files finish and only stops new files being picked.
    """
    from ...markers.job_runner import job_freeze_check as freeze_check

    return freeze_check(jm, job_id)


def _not_found_message(not_found: int, total: int, *, nothing_succeeded: bool, retry_scheduled: bool) -> str:
    """What a finished job says about files that weren't on disk.

    Path mappings are only blamed when nothing succeeded: a scan that found 115,831 previews in place and 6 files
    missing has working mappings (job c091d637).

    Args:
        not_found: Files that ended ``skipped_file_not_found``.
        total: Every file the job counted.
        nothing_succeeded: No file ended with its preview in place.
        retry_scheduled: This job queued a retry.

    Returns:
        The job log line and completion message.
    """
    if not nothing_succeeded:
        return f"{not_found:,} file(s) weren't found on disk"
    if retry_scheduled:
        return f"{not_found} of {total} item(s) weren't on disk yet. A retry is scheduled."
    return f"{not_found} of {total} item(s) weren't found on disk. See each file's reason in the Files panel."


def _node_failure_clauses(node_failed: dict[str, str]) -> list[str]:
    """``"N failed: node X unavailable (...)"`` per distinct reason, most files first.

    Args:
        node_failed: Path -> why its node couldn't run it.
    """
    counts: dict[str, int] = {}
    for why in node_failed.values():
        counts[why] = counts.get(why, 0) + 1
    return [f"{n} failed: {why}" for why, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]


_SERVER_WAIT_REASONS = {
    "skipped_not_in_library": "the server hasn't added the file to its library yet",
    "skipped_not_indexed": "the server hasn't indexed the file yet",
    "published_pending_registration": "the server hasn't registered the previews yet",
}
_WAIT_REASONS_SHOWN = 3
_WAIT_REASON_CHARS = 200


def _server_wait_reason(server_row: dict) -> str:
    """Why one server's result for a file needs another attempt, in the words the Files panel shows.

    Args:
        server_row: One entry of a file result's ``servers`` list.

    Returns:
        The reason; chapter waits carry the chapter step's own message, which also names a node that refused.
    """
    from media_preview_generator.processing.retry_queue import CHAPTER_PUBLISHER_STATUSES

    status = server_row.get("status") or ""
    if status in CHAPTER_PUBLISHER_STATUSES:
        artifacts = server_row.get("artifacts")
        chapters = artifacts.get("chapters") if isinstance(artifacts, dict) else None
        message = (chapters.get("message") if isinstance(chapters, dict) else "") or server_row.get("message") or ""
        reason = f"chapter thumbnails: {message}" if message else "chapter thumbnails aren't finished"
    else:
        reason = _SERVER_WAIT_REASONS.get(status) or server_row.get("message") or status or "unknown"
    return reason[:_WAIT_REASON_CHARS]


def _wait_reasons_text(reasons: dict[str, int] | None) -> str:
    """``"reason × 3; reason"``, most files first, capped so one job's log line stays readable.

    Args:
        reasons: Reason -> how many files it holds back, for one server.

    Returns:
        The text, or "" when there are no reasons.
    """
    if not isinstance(reasons, dict):
        return ""
    ranked = sorted(
        ((why, n) for why, n in reasons.items() if type(n) is int and n > 0), key=lambda kv: (-kv[1], kv[0])
    )
    parts = [why if n == 1 else f"{why} × {n}" for why, n in ranked[:_WAIT_REASONS_SHOWN]]
    if len(ranked) > _WAIT_REASONS_SHOWN:
        parts.append(f"{len(ranked) - _WAIT_REASONS_SHOWN} more reason(s) in the Files panel")
    return "; ".join(parts)


def _pending_server_clauses(
    pending_by_server: dict[str, int], wait_reasons_by_server: dict[str, dict[str, int]]
) -> str:
    """``"Plex needs another attempt × 4 (chapter thumbnails: ... × 3; ...)"`` per server, most files first.

    Args:
        pending_by_server: Server name -> files that need another attempt there.
        wait_reasons_by_server: Server name -> reason -> files.
    """
    clauses = []
    for name, n in sorted(pending_by_server.items(), key=lambda kv: -kv[1]):
        why = _wait_reasons_text(wait_reasons_by_server.get(name))
        clauses.append(f"{name} needs another attempt × {n}" + (f" ({why})" if why else ""))
    return ", ".join(clauses)


def _retry_wait_reasons(retry_config: dict | None) -> str:
    """Why a retry job is waiting, from the reasons its parent saved when it scheduled it.

    Args:
        retry_config: The retry job's config.

    Returns:
        The reasons across every server, or "" for a retry saved without them.
    """
    reason = (retry_config or {}).get("retry_reason")
    by_server = reason.get("wait_reasons_by_server") if isinstance(reason, dict) else None
    if not isinstance(by_server, dict):
        return ""
    merged: dict[str, int] = {}
    for reasons in by_server.values():
        if isinstance(reasons, dict):
            for why, n in reasons.items():
                if type(n) is int:
                    merged[why] = merged.get(why, 0) + n
    return _wait_reasons_text(merged)


def _file_problem_clauses(failure_count: int, outcome: dict | None, *, retry_scheduled: bool) -> list[str]:
    """What a finished job says about files that failed or weren't on disk, each count once.

    Args:
        failure_count: FFmpeg failures recorded for the job. Only used when the tally counts no failed file.
        outcome: The job's per-file outcome tally.
        retry_scheduled: This job queued a retry for stale paths.

    Returns:
        The clauses, in the order they're read: failed, not found, how many were fine.
    """
    outcome = outcome or {}
    not_found = outcome.get("skipped_file_not_found", 0)
    failed = outcome.get("failed", 0)
    total = sum(outcome.values())
    nothing_succeeded = count_successes(outcome) == 0
    # A file still waiting on its server isn't a failure of this run.
    fine = count_successes(outcome) + outcome.get("skipped_not_indexed", 0)
    # With files not found and nothing made, the not-found clause already says the run made nothing.
    tally_failed = failed > 0 and not (not_found > 0 and nothing_succeeded)

    clauses = []
    if tally_failed and fine == 0:
        clauses.append(
            f"{failed} of {total} item(s) failed; no previews were generated. Check the per-item logs above."
        )
    elif tally_failed:
        clauses.append(f"{failed:,} file(s) failed")
    elif failure_count:
        clauses.append(f"{failure_count:,} file(s) failed")
    if not_found > 0:
        clauses.append(
            _not_found_message(not_found, total, nothing_succeeded=nothing_succeeded, retry_scheduled=retry_scheduled)
        )
    if tally_failed and fine > 0:
        clauses.append(f"{fine:,} of {total:,} file(s) were fine")
    return clauses


def _chapter_completion_warning(
    publishers: list[dict] | None, *, include_pending: bool, truncated: bool = False
) -> str | None:
    """Summarize incomplete chapter artifacts while preserving successful scrubber counts.

    Args:
        publishers: The current run's aggregates, or merged latest chain aggregates.
        include_pending: Include waiting chapters when no retry message already explains them.
        truncated: Some incomplete chapter rows exceeded their own retention cap and could not be retried.

    Returns:
        A completion warning, or None when all enabled chapter work is complete.
    """
    failed = pending = 0
    for publisher in publishers or []:
        if not isinstance(publisher, dict) or not isinstance(publisher.get("counts"), dict):
            continue
        counts = publisher["counts"]
        for status, is_pending in (("published_chapters_failed", False), ("published_pending_chapters", True)):
            count = counts.get(status, 0)
            if type(count) is not int or count < 1:
                continue
            if is_pending:
                pending += count
            else:
                failed += count
    parts = []
    if failed:
        parts.append(f"chapter thumbnails failed for {failed:,} server item(s)")
    if include_pending and pending:
        parts.append(f"chapter thumbnails remain incomplete for {pending:,} server item(s)")
    if truncated:
        parts.append("additional chapter thumbnails remain incomplete; run the library again after resolving the cause")
    if not parts:
        return None
    return "Previews ready; " + "; ".join(parts) + ". See the Files panel for details."


_FILE_COUNT_NAME = re.compile(r"\d+ files?$")


def _retry_job_label(parent_name: str, paths: list[str]) -> str:
    """Name a retry job after its parent, counting the files the retry itself runs.

    A parent named for its file count ("8 files", "Manual: 8 files") would otherwise label a 4-file retry
    "Retry: 8 files". A parent with a real title keeps it.

    Args:
        parent_name: The parent job's name (a retry's own "Retry: " prefix is dropped, so it never stacks).
        paths: The files this retry runs.

    Returns:
        ``"Retry: <name>"``.
    """
    name = parent_name.removeprefix("Retry: ")
    count = "1 file" if len(paths) == 1 else f"{len(paths)} files"
    if not name:
        name = os.path.basename(paths[0]) if len(paths) == 1 else count
    else:
        name = _FILE_COUNT_NAME.sub(count, name)
    return f"Retry: {name}"


def _classify_job_completion(
    *,
    failures: list,
    outcome: dict | None,
    is_retry: bool,
    retry_paths: list,
    spawned_retry_id: str | None,
    total_paths: int,
    resolved_count: int,
) -> str:
    """Classify a finished job as ``"error"`` (red badge) or ``"warning"`` (amber).

    Pure function so the classification rule is testable without spinning
    up the whole ``run_job`` closure.

    Returns:
        ``"error"`` for hard failures (nothing succeeded, unresolved retry
        paths, every file missing on disk), or ``"warning"`` for partial
        failures where at least one item succeeded.

    Rule change (deea99db regression): the classifier used to start with
    ``bool(failures)`` — any single FFmpeg crash flipped the badge red
    regardless of how many items succeeded. On a 128k-item scan with one
    FFmpeg crash and 128000 successes, the badge reported "Failed".
    We now treat a non-empty ``failures`` list the same as any other
    partial failure: red only when the all-failed gate (nothing in the
    success columns) also trips.
    """
    outcome = outcome or {}
    success_total = count_successes(outcome)
    has_any_failure = bool(failures) or outcome.get("failed", 0) > 0
    all_not_found = success_total == 0 and outcome.get("skipped_file_not_found", 0) > 0 and not spawned_retry_id
    all_items_failed = has_any_failure and success_total == 0
    nothing_resolved = total_paths > 0 and resolved_count == 0 and not spawned_retry_id
    retry_exhausted = is_retry and bool(retry_paths) and not spawned_retry_id

    # A retry chain that exhausted is only a *total* failure (red) when nothing
    # succeeded. If it still produced previews (success_total > 0), it's a
    # partial failure (amber) — the same rule every other gate already follows
    # (all_items_failed requires success_total == 0). Without the guard, a retry
    # job that generated N previews but couldn't register a few genuinely-
    # missing files showed red "Failed" (job 67f7bf2a: generated 11, 0 hard
    # failures, 26 unregistered missing files → was red, should be amber).
    if all_items_failed or all_not_found or nothing_resolved or (retry_exhausted and success_total == 0):
        return "error"
    return "warning"


def _retry_completion_message(
    *,
    retry_paths: list,
    spawned_retry_id: str | None,
    pending_by_server: dict,
    effective_max: int,
) -> tuple[str, str]:
    """Decide what the per-job log line should say when a retry job finishes.

    Pre-fix every retry's tail logged ``"Retry job completed successfully"`` —
    even when ``retry_paths`` was non-empty and no further retry was spawned
    (chain exhausted). The parent was being marked FAILED a few lines up with
    "Source server did not register N file(s)…", so the child's success log
    contradicted the chain's actual outcome and misled anyone reading
    per-job logs. Verified across 4 separate exhausted chains
    (``1e858ad7``, ``ef161db5``, ``41e4c860``, ``5db48618`` on 2026-05-14).

    Returns:
        ``("INFO", "Retry job completed successfully")`` when the chain succeeded.
        ``("WARNING", "N file(s) still need attention … after M retries, …")`` when
        ``retry_paths`` is non-empty AND ``spawned_retry_id`` is ``None``
        (chain ran out of attempts).
    """
    if retry_paths and not spawned_retry_id:
        pending_summary = (
            ", ".join(
                f"{name} needs another attempt × {n}"
                for name, n in sorted(pending_by_server.items(), key=lambda kv: -kv[1])
            )
            or f"{len(retry_paths)} path(s) still incomplete"
        )
        return "WARNING", f"{_gave_up_text(len(retry_paths), effective_max)} ({pending_summary})"
    return "INFO", "Retry job completed successfully"


def _log_item_complete(display_name: str, title: str, success: bool) -> None:
    """Log one finished file of a preview job.

    The checking stage finishes every already-done file of a scan (4 INFO lines per such file were 92% of a 12 h log),
    so its successes are DEBUG: the job's "Processing complete: …" line counts them.

    Args:
        display_name: The worker that finished it, or the checking stage's ``CHECK_STAGE_WORKER_NAME``.
        title: The file's title.
        success: Whether it succeeded.
    """
    from ...jobs.dispatcher import CHECK_STAGE_WORKER_NAME

    level = "DEBUG" if success and display_name == CHECK_STAGE_WORKER_NAME else "INFO"
    logger.log(level, "{} completed: {!r} ({})", display_name, title, "success" if success else "failed")


def _retries_text(count: int) -> str:
    return f"{count} {'retry' if count == 1 else 'retries'}"


def _gave_up_text(file_count: int, retries: int) -> str:
    """The final give-up of a retry chain, as the job log and the chain head's row say it."""
    return (
        f"{file_count} file(s) still need attention after {_retries_text(retries)}, so no more "
        "retries are queued. The next scheduled scan will pick them up."
    )


def _chain_leftover_warning(not_found: int, failed: int) -> str | None:
    """What a retry chain that finished still warns about on its head's row.

    A chain re-runs the files waiting on a server and a webhook's missing files. A scan's files that failed or
    weren't on disk get no retry, so the chain finishing must not wipe them to a green "Completed".

    Args:
        not_found: Files whose latest result is still ``skipped_file_not_found``.
        failed: Files whose latest result is still ``failed``.

    Returns:
        The warning, or None when every file finished.
    """
    parts = []
    if failed:
        parts.append(f"{failed} file(s) failed")
    if not_found:
        parts.append(_not_found_message(not_found, not_found, nothing_succeeded=False, retry_scheduled=False))
    return _join_error_clauses(parts) or None


def _not_indexed_message(count: int, *, is_retry: bool, retry_attempt: int, effective_max: int) -> str:
    """Why files still waiting for the media server to index them get no retry from this job.

    Only called when this job queued no retry: the chain ran out of retries, retries are off, or nothing was flagged
    for one.

    Args:
        count: Files that ended ``skipped_not_indexed``.
        is_retry: Whether this job is a retry of a chain.
        retry_attempt: Which retry it is (0 for the original job).
        effective_max: The retry count in force.

    Returns:
        The job log line and completion warning.
    """
    if is_retry and retry_attempt >= effective_max:
        return _gave_up_text(count, retry_attempt)
    if effective_max <= 0:
        return (
            f"{count} file(s) weren't indexed by the media server yet, and retries are off (Settings → Processing options → Retry policy). "
            "The next scheduled scan will pick them up."
        )
    return (
        f"{count} file(s) weren't indexed by the media server yet, and no retry was queued for them. "
        "The next scheduled scan will pick them up."
    )


def _format_retry_wait_server_label(parent_job, run_job_config) -> str:
    """Name the servers whose items need another attempt in the retry-wait log.

    Pure function so the five fallback cells (1/2/3+ pending publishers,
    pin-match-source, generic) are testable without spinning up the
    ``run_job`` closure. Resolution order:

    1. Walk the parent (chain head) ``publishers`` snapshot and name every
       server with a non-zero pending count. Same source of truth that
       ``/api/jobs/<id>/attempts``'s ``_pending_servers`` helper uses, so
       the log copy can't drift from the modal's per-pill vendor chips.
    2. If no parent publishers data, fall back to an explicit publish-pin
       (``run_job_config.config["server_id"]``) — but only when it matches
       the retry's top-level ``server_id``. The top-level fields are
       source attribution (who fired the webhook), so naming them when
       they don't match the pin would re-introduce the same source-vs-
       target conflation that shipped as chain ``2f7132d5`` on 2026-05-13.
    3. Otherwise, the generic ``"the media server"`` — accurate for both
       single-server and fan-out topologies.
    """
    from media_preview_generator.processing.retry_queue import publisher_retry_count

    pending_labels: list[str] = []
    for pub in (parent_job.publishers or []) if parent_job else []:
        if not isinstance(pub, dict):
            continue
        counts = pub.get("counts") or {}
        if not isinstance(counts, dict):
            continue
        if publisher_retry_count(pub) > 0:
            label = pub.get("server_name") or (pub.get("server_type") or "").title() or None
            if label:
                pending_labels.append(label)

    if pending_labels:
        if len(pending_labels) == 1:
            return pending_labels[0]
        if len(pending_labels) == 2:
            return f"{pending_labels[0]} and {pending_labels[1]}"
        return ", ".join(pending_labels[:-1]) + f", and {pending_labels[-1]}"

    if run_job_config is not None:
        pin_id = (run_job_config.config or {}).get("server_id")
        if pin_id and pin_id == run_job_config.server_id:
            pin_label = run_job_config.server_name or (
                run_job_config.server_type.title() if run_job_config.server_type else None
            )
            if pin_label:
                return pin_label

    return "the media server"


def _format_eta(seconds: float) -> str:
    """Format seconds into a human-readable ETA string.

    Used by ``run_job``'s worker_callback to surface FFmpeg's
    ``remaining_time`` as a UI-friendly string (e.g. ``2m 5s``).
    """
    if seconds < 60:
        return f"{int(seconds)}s"
    elif seconds < 3600:
        return f"{int(seconds // 60)}m {int(seconds % 60)}s"
    else:
        return f"{int(seconds // 3600)}h {int((seconds % 3600) // 60)}m"


def _join_error_clauses(parts: list[str]) -> str:
    """Join independent failure clauses into one readable summary.

    Each part may be a short clause (``"3 path(s) sent for retry"``) or a
    full multi-sentence message (``"... no previews were generated. Check the
    per-item logs above."``). A fixed ``", "`` join collided with parts that
    already ended in ``.``, producing ``"...logs above., Could not find ..."``.
    We strip any trailing sentence punctuation from each part and separate
    them with ``". "`` so the result reads as clean sentences.
    """
    cleaned = [p.strip().rstrip(".!?").strip() for p in parts if p and p.strip()]
    return ". ".join(c for c in cleaned if c)


def _build_selected_gpus(settings, detected: list[dict] | None = None) -> list:
    """Build the selected_gpus list from gpu_config and GPU cache.

    Merges persisted gpu_config (enabled/workers/ffmpeg_threads per GPU)
    with the live GPU detection cache.  Only enabled GPUs are returned.
    The ``ffmpeg_threads`` value from gpu_config is attached to each
    gpu_info dict so WorkerPool._create_worker can pick it up.

    Args:
        settings: SettingsManager instance.
        detected: GPUs from ``_ensure_gpu_cache()``. Callers holding the settings lock must pass it (taken before
            the lock) so detection, which can take seconds, never runs under that lock. When omitted, GPUs are
            detected (or read from the cache) here.

    Returns:
        List of (gpu_type, gpu_device, gpu_info) tuples for enabled GPUs.

    """
    if detected is None:
        from ._helpers import _ensure_gpu_cache

        detected = _ensure_gpu_cache()
    cached_gpus = detected

    gpu_config = settings.gpu_config  # list of per-GPU config dicts

    # Build a lookup from device path -> gpu_config entry
    config_by_device = {
        entry["device"]: entry for entry in gpu_config if isinstance(entry, dict) and entry.get("device")
    }

    selected = []
    groups = settings.get("worker_groups")
    if isinstance(groups, list):
        from ...worker_groups import configured_group_totals, member_policies

        # A node's GPU is not this app's hardware, even when its device string matches a local one.
        policies = [p for p in member_policies(groups) if not p.get("node")]
        grouped_devices = {p["device"] for p in policies if p["resource"] == "gpu" and p["enabled"]}
        for g in cached_gpus:
            device = g.get("device", "")
            if device not in grouped_devices or g.get("status") == "failed":
                continue
            group_entry = config_by_device.get(device, {})
            info = dict(g)
            info["ffmpeg_threads"] = group_entry.get("ffmpeg_threads", 2)
            info["workers"] = configured_group_totals([p for p in policies if p.get("device") == device])[0]
            selected.append((g["type"], device, info))
        return selected
    for g in cached_gpus:
        if g.get("status") == "failed":
            continue
        device = g.get("device", "")
        entry = config_by_device.get(device)
        if entry is not None:
            if not entry.get("enabled", True):
                continue
            workers = entry.get("workers", 1)
            if workers <= 0:
                continue
            info = dict(g)
            info["ffmpeg_threads"] = entry.get("ffmpeg_threads", 2)
            info["workers"] = workers
            selected.append((g["type"], device, info))
        else:
            # GPU not in config yet (newly detected); include with defaults
            info = dict(g)
            info["ffmpeg_threads"] = 2
            info["workers"] = 1
            selected.append((g["type"], device, info))

    return selected


def _is_force_fire_now_set(job_manager, job_id: str) -> bool:
    """Return True iff the Job's config carries ``force_fire_now: True``.

    Extracted from the retry backoff-wait loop so the writer
    (``api_jobs.retry_now``) and the reader (the wait loop's polling
    branch) are coupled to a single helper. Otherwise a typo on either
    side (``force_fire`` vs ``force_fire_now``) would silently disable
    the "Retry now" button without breaking any single-sided test.

    Returns False when the Job is missing (race with deletion); the
    caller treats that as "don't force-fire" and waits out the
    countdown normally.
    """
    job = job_manager.get_job(job_id)
    if job is None:
        return False
    return bool((job.config or {}).get("force_fire_now"))


def _preview_retry_deadline(config: dict, now: datetime) -> datetime:
    """Return the saved retry deadline so a restart does not renew the backoff.

    Args:
        config: Persisted retry configuration, including its scheduled time.
        now: Current UTC time, used for legacy retries without a valid deadline.

    Returns:
        The retry deadline as an aware UTC datetime.
    """
    raw = config.get("scheduled_at")
    try:
        due = datetime.fromisoformat(raw) if raw else None
    except (TypeError, ValueError):
        due = None
    if due is not None:
        return due.replace(tzinfo=UTC) if due.tzinfo is None else due.astimezone(UTC)
    return now + timedelta(seconds=max(1, int(config.get("retry_delay", 30))))


def resume_running_and_drain_pending() -> None:
    """Wake eligible pending jobs without clearing any job's own pause causes."""
    from ..jobs import get_job_manager
    from ..settings_manager import get_settings_manager

    if get_settings_manager().processing_paused:
        return
    jm = get_job_manager()
    pending = sorted(jm.get_pending_jobs(), key=lambda j: (j.priority, j.created_at or ""))
    from ...jobs.admission import finish_admission, prepare_admissions

    prepare_admissions(jm, pending)
    for pj in pending:
        if not (pj.config or {}).get("is_retry_chain") and not jm.is_pause_requested(pj.id):
            try:
                _start_job_async(pj.id, pj.config or {})
            except Exception:
                finish_admission(pj.id, None)
                logger.exception("Could not launch queued job {}; keeping the remaining queue available", pj.id)


def _start_job_async(job_id: str, config_overrides: dict | None = None):
    """Start job execution in a background thread.

    If a thread is already in-flight for *job_id* (e.g. still scanning
    libraries after a revive), no second thread is started, to avoid
    duplicate work.

    Intro & Credits jobs are handed to their own runner, so every start path (manual resume, pending drain,
    restart requeue, reprocess) runs them with the marker pipeline.
    """
    if config_overrides:
        config_overrides = {key: value for key, value in config_overrides.items() if key not in _RUNNER_STATE_KEYS}
    try:
        queued = get_job_manager().get_job(job_id)
    except Exception as exc:
        # Without its saved state we cannot safely select a runner or honor a
        # webhook deadline. Leave it pending for a later resume/recovery call.
        logger.error("Could not read job {} before starting; leaving it unchanged: {}", job_id, exc)
        return
    if queued is None:
        return
    # A retry head summarizes its children; its original scope must never run again.
    # Check identity, not last_outcome, which changes while a child finishes.
    if (queued.config or {}).get("is_retry_chain"):
        return
    if queued.kind == JOB_KIND_INTRO_CREDITS:
        from ...markers.job_runner import start_intro_credits_job_async

        start_intro_credits_job_async(job_id, config_overrides)
        return
    if queued.kind == JOB_KIND_LOUDNESS:
        from ...loudness.job import start_loudness_job_async

        start_loudness_job_async(job_id, config_overrides)
        return
    if queued.kind == JOB_KIND_VOICE:
        from ...voice.job import start_voice_job_async

        start_voice_job_async(job_id, config_overrides)
        return
    from ..webhooks import ensure_pending_webhook

    if ensure_pending_webhook(job_id):
        return
    if (config_overrides or {}).get("webhook_debounce_pending") is True:
        # A timer can close the batch while restart/resume holds an earlier snapshot.
        # Use the final paths; never reinstall that snapshot's obsolete deadline.
        current = get_job_manager().get_job(job_id)
        if current is None or current.status != JobStatus.PENDING:
            return
        config_overrides = dict(current.config)
    admission_job = queued
    with _inflight_lock:
        duplicate = job_id in _inflight_jobs
        terminal = False
        if not duplicate:
            try:
                current = get_job_manager().get_job(job_id)
                if current is not None:
                    admission_job = current
                terminal = current is None or current.status in (
                    JobStatus.CANCELLED,
                    JobStatus.COMPLETED,
                    JobStatus.FAILED,
                )
            except Exception as exc:
                logger.debug("Could not re-read job {} before starting its thread: {}", job_id, exc)
                # A failed lookup is unknown, unlike a successful missing-row read. Let the preview thread
                # report the error unless the last successful read already proved the job terminal.
                terminal = queued is not None and queued.status in (
                    JobStatus.CANCELLED,
                    JobStatus.COMPLETED,
                    JobStatus.FAILED,
                )
            if not terminal:
                _inflight_jobs.add(job_id)
    if duplicate or terminal:
        if duplicate:
            logger.info("Skipping duplicate _start_job_async for {}: already in flight", job_id)
        return

    from ...jobs.admission import claim_admission, finish_admission

    try:
        admission_owner = claim_admission(get_job_manager(), job_id, job=admission_job)
    except BaseException:
        finish_admission(job_id, None)
        with _inflight_lock:
            _inflight_jobs.discard(job_id)
        raise

    def run_job_once():
        log_handler_id = None
        job_manager = None
        # ``_slot["held"]`` tracks whether this thread holds a JobGate start-up slot. It is given back once the
        # files are submitted (``_on_dispatch_start``) or, failing that, by the outer finally. Release-without-hold
        # would let an extra job through the gate — the early-exception branches all run BEFORE the gate is
        # acquired, so ``held`` stays False for those paths.
        _slot = {"held": False}

        def _give_back_slot() -> None:
            from ..job_gate import get_job_gate

            release_slot(_slot, get_job_gate())

        try:
            from ...config import ConfigValidationError, load_config
            from ...jobs.orchestrator import run_processing
            from ...jobs.worker import JOB_LOG_SKIP, is_job_thread_for, register_job_thread
            from ...processing.generator import (
                _verify_tmp_folder_health,
                clear_failures,
                failure_scope,
                get_failures,
                set_file_result_callback,
            )
            from ...utils import setup_working_directory as create_working_directory
            from ..settings_manager import get_settings_manager

            # Register THIS job's main thread under THIS job's id so the
            # per-job log handler captures only this job's messages, not a
            # concurrently-running sibling job's (D5).
            register_job_thread(job_id)

            job_manager = get_job_manager()
            job = job_manager.get_job(job_id)
            if not job or (job.config or {}).get("is_retry_chain"):
                return
            parked_reference = (job.config or {}).get("parked_checkpoint")
            continuation = None

            if get_settings_manager().processing_paused:
                merged = {**(job.config or {}), **(config_overrides or {})}
                updates = dict(config_overrides or {})
                wp = merged.get("webhook_paths")
                if wp and not merged.get("webhook_basenames"):
                    updates["webhook_basenames"] = [os.path.basename(p) for p in wp][:20]
                    if not merged.get("path_count"):
                        updates["path_count"] = len(wp)
                # Only these keys: a read-then-replace could put back a key another thread changed meanwhile.
                job_manager.merge_job_config(job_id, updates)
                logger.info("Job {} not started: global processing paused; job remains pending", job_id)
                return

            def job_thread_filter(record: dict) -> bool:
                """Capture only THIS job's thread messages.

                The thread→job_id mapping in worker.py is keyed per job, so
                a sibling job's worker threads (e.g. a Radarr webhook
                completing while a manual library scan is winding down)
                won't leak into this job's log buffer (D5). A record bound
                with ``JOB_LOG_SKIP`` is the app log's only.
                """
                return not record["extra"].get(JOB_LOG_SKIP) and is_job_thread_for(record["thread"].id, job_id)

            sm = get_settings_manager()
            job_log_level = sm.get("log_level", "INFO").upper()

            log_handler_id = logger.add(
                JobLogSink(job_manager, job_id),
                level=job_log_level,
                format="{message}",
                filter=job_thread_filter,
            )

            job = job_manager.get_job(job_id)
            if job and config_overrides:
                # Only the override keys: a read-then-replace could put back a key another thread changed meanwhile.
                job_manager.merge_job_config(job_id, config_overrides)

            # Ensure webhook_basenames is populated for UI file display.
            # Some code paths (resume from pause, requeue after restart)
            # pass config_overrides without basenames, so derive them from
            # webhook_paths when missing.
            job = job_manager.get_job(job_id)
            if job:
                cfg = job.config or {}
                wp = cfg.get("webhook_paths")
                if wp and not cfg.get("webhook_basenames"):
                    derived = {"webhook_basenames": [os.path.basename(p) for p in wp][:20]}
                    if not cfg.get("path_count"):
                        derived["path_count"] = len(wp)
                    job_manager.merge_job_config(job_id, derived)

            # Job stays PENDING until _on_dispatch_start fires (the
            # moment the shared dispatcher actually pulls the first
            # item for this job from the worker pool). Before this
            # gate existed we flipped to RUNNING as soon as the job
            # thread woke up, which painted a misleading picture:
            # during webhook bursts 30+ threads would all show
            # ``running`` while only the one holding the worker pool
            # was actually processing.
            #
            # To keep the UI informative while still PENDING, push a
            # user-visible status message — the dashboard reads
            # ``current_item`` regardless of job status, so this shows
            # in the progress strip without claiming the job is
            # actually running yet.
            if not parked_reference:
                job_manager.update_progress(
                    job_id,
                    percent=0,
                    processed_items=0,
                    total_items=0,
                    current_item="Starting: loading configuration...",
                )

            try:
                config = load_config()
            except ConfigValidationError as exc:
                detail = "; ".join(exc.errors)
                job_manager.complete_job(
                    job_id,
                    error=f"Configuration validation failed: {detail}",
                )
                return

            settings = get_settings_manager()

            from ...config import (
                derive_legacy_plex_view,
                normalize_exclude_paths,
                normalize_path_mappings,
                split_library_selectors,
            )

            # Layer the per-server Plex view over legacy global keys so reads
            # here match what load_config does. Without this, a settings.json
            # that only has media_servers[N] (no legacy plex_url/plex_token/etc)
            # would miss them at job-start time.
            #
            # Multi-Plex support: when this job is pinned to a specific server
            # via config_overrides["server_id"], project from THAT entry so the
            # legacy orchestrator path uses the right Plex URL, token, config
            # folder, and path mappings — not whatever media_servers[0] has.
            pinned_server_id = (config_overrides or {}).get("server_id") or None
            plex_view = derive_legacy_plex_view(
                settings.get("media_servers") or [],
                server_id=pinned_server_id,
            )
            effective = {**settings.get_all(), **plex_view}

            plex_url = effective.get("plex_url")
            plex_token = effective.get("plex_token")
            plex_config_folder = effective.get("plex_config_folder")
            server_display_name = effective.get("server_display_name")
            if plex_url:
                config.plex_url = plex_url
            if plex_token:
                config.plex_token = plex_token
            if plex_config_folder:
                config.plex_config_folder = plex_config_folder
            # K3: thread the per-server display name so log emitters in the
            # legacy resolver/worker path prefix lines as "[<name>] ...".
            # Critical when this job is pinned to a specific server in a
            # multi-Plex install — without this every log line would just
            # say "Plex" with no disambiguation.
            if server_display_name:
                config.server_display_name = server_display_name
            elif pinned_server_id and not _pins_non_plex_server(settings.get("media_servers"), pinned_server_id):
                # Caller asked for a specific Plex server but derive_legacy_plex_view didn't find it — log a WARN so
                # misuse is easy to spot. A job pinned to an Emby or Jellyfin server has no Plex view by design.
                logger.warning(
                    "Job pinned to server_id={!r} but no matching Plex entry was found; "
                    "falling back to the first-enabled Plex view. "
                    "Check that the configured server still exists.",
                    pinned_server_id,
                )

            selected_libs = effective.get("selected_libraries", [])
            if selected_libs:
                selected_ids, selected_titles = split_library_selectors(selected_libs)
                config.plex_library_ids = selected_ids or None
                config.plex_libraries = selected_titles

            path_mappings = normalize_path_mappings(effective)
            if path_mappings:
                config.path_mappings = path_mappings
            config.exclude_paths = normalize_exclude_paths(effective.get("exclude_paths"))
            if effective.get("plex_videos_path_mapping"):
                config.plex_videos_path_mapping = effective.get("plex_videos_path_mapping")
            if effective.get("plex_local_videos_path_mapping"):
                config.plex_local_videos_path_mapping = effective.get("plex_local_videos_path_mapping")

            if config_overrides:
                for key, value in config_overrides.items():
                    if key == "selected_libraries":
                        selected_ids, selected_titles = split_library_selectors(value)
                        config.plex_library_ids = selected_ids or None
                        config.plex_libraries = selected_titles
                    elif key == "selected_library_ids":
                        selected_ids, _ = split_library_selectors(value)
                        config.plex_library_ids = selected_ids or None
                    elif key == "libraries":
                        by_server: dict[str, list[str]] = {}
                        for pair in value or []:
                            ids = by_server.setdefault(str(pair["server_id"]), [])
                            if str(pair["library_id"]) not in ids:
                                ids.append(str(pair["library_id"]))
                        config.library_ids_by_server = by_server or None
                    elif key == "force_generate":
                        config.regenerate_thumbnails = bool(value)
                    elif key == "redo_older":
                        config.redo_older = frozenset(redo_scope(value))
                        config.redo_previews_since = (
                            _previews_since_epoch() if "previews" in config.redo_older else None
                        )
                    elif key == "webhook_paths":
                        config.webhook_paths = [str(path).strip() for path in value if str(path).strip()]
                    elif key == "regenerated_paths":
                        if isinstance(value, list | tuple):
                            config.regenerated_paths = frozenset(str(path) for path in value if path) or None
                    elif key == "webhook_deleted_paths":
                        # Radarr/Sonarr deletedFiles[] from upgrade events.
                        # Forwarded to process_canonical_path so cleanup +
                        # deleted-path nudge target the right paths.
                        if isinstance(value, list | tuple):
                            config.webhook_deleted_paths = [
                                str(path).strip() for path in value if str(path).strip()
                            ] or None
                    elif key == "source":
                        # Trigger pill (sonarr/radarr/sportarr/plex/…) so
                        # spawned retry-chain rows can render the same
                        # source pill the parent dispatch row carries.
                        if value:
                            config.webhook_source = str(value).strip().lower() or None
                    elif key == "webhook_item_id_hints":
                        # Per-path ``{server_id: item_id}`` hints from vendor
                        # webhooks — passed through to process_canonical_path
                        # so it skips reverse lookups.
                        if isinstance(value, dict) and value:
                            cleaned: dict[str, dict[str, str]] = {}
                            for path, by_server in value.items():
                                if not isinstance(path, str) or not path:
                                    continue
                                if not isinstance(by_server, dict):
                                    continue
                                inner = {
                                    str(sid): str(item_id) for sid, item_id in by_server.items() if sid and item_id
                                }
                                if inner:
                                    cleaned[path] = inner
                            config.webhook_item_id_hints = cleaned or None
                    elif key == "server_id":
                        # Pin downstream dispatchers to publish for this server only.
                        config.server_id_filter = str(value) if value else None
                    elif key in ("lookback_hours", "library_ids") and config_overrides.get("source") == (
                        RECENTLY_ADDED_JOB_SOURCE
                    ):
                        # A scheduled "Recently added" scan (_start_recently_added_job_async).
                        if key == "lookback_hours":
                            config.recently_added_since = _recently_added_since(job, value)
                        else:
                            config.recently_added_library_ids = [str(v) for v in value or []] or None
                    elif key in ("follow_up_kinds", "make_previews") and config_overrides.get("source") == (
                        RECENTLY_ADDED_JOB_SOURCE
                    ):
                        if key == "follow_up_kinds":
                            config.recently_added_follow_up_kinds = (
                                [str(v) for v in value] if value is not None else None
                            )
                        else:
                            config.recently_added_make_previews = bool(value)
                    elif key in _CONFIG_ATTRIBUTE_OVERRIDES:
                        setattr(config, key, value)
                    elif hasattr(config, key):
                        # Every start path replays the saved job config here (revival, resume, Reprocess,
                        # schedules), so only the allow-listed attributes may reach Config.
                        logger.warning(
                            "Job {}: ignored config override {!r}, which a job can't set", job_id[:8], str(key)
                        )

            config.working_tmp_folder = create_working_directory(config.tmp_folder)
            logger.debug("Created working temp folder: {}", config.working_tmp_folder)

            tmp_ok, tmp_messages = _verify_tmp_folder_health(config.working_tmp_folder)
            for message in tmp_messages:
                logger.warning(
                    "Working temp folder health check on {}: {}. "
                    "If the message above mentions disk space or permissions, fix that and the next job "
                    "should succeed; otherwise jobs may fail. The current job will still attempt to run.",
                    config.working_tmp_folder,
                    message,
                )
                job_manager.add_log(job_id, f"WARNING - {message}")
            if not tmp_ok:
                raise RuntimeError(f"Working temp folder is not healthy: {config.working_tmp_folder}")

            selected_gpus = _build_selected_gpus(settings)

            def progress_callback(
                current: int,
                total: int,
                message: str,
                percent_override: float | None = None,
            ):
                """Update job progress from processing."""
                if percent_override is not None:
                    percent = percent_override
                else:
                    percent = (current / total * 100) if total > 0 else 0
                job_manager.update_progress(
                    job_id,
                    percent=percent,
                    processed_items=current,
                    total_items=total,
                    current_item=message,
                )

            def worker_callback(workers_list):
                """Update worker statuses from processing."""
                active_worker_keys = set()
                for worker_data in workers_list:
                    worker_key = f"{worker_data['worker_type']}_{worker_data['worker_id']}"
                    active_worker_keys.add(worker_key)
                    remaining_time = worker_data.get("remaining_time")
                    worker_eta = ""
                    if isinstance(remaining_time, int | float) and remaining_time > 0:
                        worker_eta = _format_eta(float(remaining_time))
                    status = WorkerStatus(
                        worker_id=worker_data["worker_id"],
                        slot_number=worker_data.get("slot_number", 0),
                        worker_type=worker_data["worker_type"],
                        worker_name=worker_data["worker_name"],
                        status=worker_data["status"],
                        job_id=worker_data.get("job_id"),
                        current_file=worker_data.get("current_file", ""),
                        current_title=worker_data.get("current_title", ""),
                        library_name=worker_data.get("library_name", ""),
                        progress_percent=worker_data.get("progress_percent", 0),
                        speed=worker_data.get("speed", "0.0x"),
                        eta=worker_eta,
                        ffmpeg_started=bool(worker_data.get("ffmpeg_started", False)),
                        current_phase=worker_data.get("current_phase", "") or "",
                        chapter_progress=worker_data.get("chapter_progress"),
                        fallback_active=bool(worker_data.get("fallback_active", False)),
                        fallback_reason=worker_data.get("fallback_reason"),
                        fallback_title=worker_data.get("fallback_title", "") or "",
                        fallback_until=worker_data.get("fallback_until"),
                        group_id=worker_data.get("group_id"),
                        member_id=worker_data.get("member_id"),
                        group_name=worker_data.get("group_name"),
                        group_resource=worker_data.get("group_resource"),
                        retiring=bool(worker_data.get("retiring", False)),
                        node=worker_data.get("node"),
                        node_state=worker_data.get("node_state"),
                    )
                    job_manager.update_worker_status(worker_key, status)
                job_manager.prune_worker_statuses(active_worker_keys)
                job_manager.emit_worker_statuses()

            _retry_cancelled = False
            run_job_config = job_manager.get_job(job_id)
            if run_job_config and run_job_config.config.get("is_retry") and not parked_reference:
                import time as _time

                retry_now = datetime.now(UTC)
                retry_due = _preview_retry_deadline(run_job_config.config, retry_now)
                delay_sec = max(0, math.ceil((retry_due - retry_now).total_seconds()))
                if delay_sec:
                    from ..job_gate import get_job_gate

                    get_job_gate().defer_preflight(job_id)
                retry_eta = retry_due.isoformat()
                # Seal legacy deadlines too: restarting during their first wait must not reset it.
                job_manager.merge_job_config(job_id, {"scheduled_at": retry_eta})
                _parent_job_id = (run_job_config.config or {}).get("parent_job_id")
                _parent_job = job_manager.get_job(_parent_job_id) if _parent_job_id else None
                _server_label = _format_retry_wait_server_label(_parent_job, run_job_config)
                if _parent_job is not None and _server_label == "the media server":
                    logger.debug(
                        "retry-wait label fell through to generic: parent {} publishers had no pending counts",
                        _parent_job_id,
                    )
                _why = _retry_wait_reasons(run_job_config.config)
                job_manager.add_log(
                    job_id,
                    f"INFO - Waiting {delay_sec}s before retry ({_server_label} needs another attempt"
                    + (f"; {_why})" if _why else ")"),
                )
                job_manager.update_progress(
                    job_id,
                    percent=0,
                    processed_items=0,
                    total_items=0,
                    current_item=f"Retry starting in {delay_sec}s...",
                    retry_eta=retry_eta,
                    retry_wait_total=delay_sec,
                )
                elapsed = 0
                while elapsed < delay_sec:
                    if job_manager.is_cancellation_requested(job_id):
                        _retry_cancelled = True
                        break
                    # "Retry now" signal: the api_jobs.retry_now endpoint
                    # sets force_fire_now on this Job's config when the
                    # operator clicks the modal button. Break out of the
                    # backoff loop immediately so the gate-acquire + run
                    # happens without waiting out the remaining countdown.
                    if _is_force_fire_now_set(job_manager, job_id):
                        job_manager.add_log(
                            job_id,
                            "INFO - Retry started now, as you asked",
                        )
                        break
                    if get_settings_manager().processing_paused:
                        _time.sleep(0.5)
                        continue
                    sleep_chunk = min(2, delay_sec - elapsed)
                    _time.sleep(sleep_chunk)
                    elapsed += sleep_chunk
                    remaining = max(0, int(delay_sec - elapsed))
                    job_manager.update_progress(
                        job_id,
                        percent=0,
                        processed_items=0,
                        total_items=0,
                        current_item=f"Retry starting in {remaining}s...",
                    )
                # Wait done — clear the countdown so the UI flips back
                # to a normal progress card the moment work begins.
                job_manager.update_progress(
                    job_id,
                    current_item="",
                    retry_eta=None,
                    retry_wait_total=None,
                )

            # Per-job failure scope — isolates this job's failure records
            # from any concurrent job in the same process.  Workers running
            # on behalf of this job re-enter the same scope on their own
            # threads (see worker._process_item) so record_failure() calls
            # deep inside the FFmpeg path land in this job's bucket.
            _job_scope = ExitStack()
            _job_scope.enter_context(failure_scope(job_id))
            try:
                if _retry_cancelled:
                    job_manager.add_log(job_id, "WARNING - Retry cancelled by user during wait")
                    job_manager.cancel_job(job_id)
                else:
                    # --- Start-up gate ------------------------------------
                    # Acquire AFTER the retry-backoff wait so a 60-minute
                    # backoff doesn't idle-hold a slot and BEFORE
                    # run_processing so enumeration/API calls are bounded.
                    # The slot goes back as soon as the files are submitted
                    # (``_on_dispatch_start``).
                    # Cancel-while-waiting is handled by acquire() polling
                    # cancel_check; returns False so we transition the
                    # job to CANCELLED without ever consuming a slot.
                    from ..job_gate import get_job_gate

                    def _on_wait(active: int) -> None:
                        # Fires on every 1s poll tick while waiting.
                        # Safe to take job_manager._lock here — the gate
                        # releases its Condition during wait(), and no
                        # job_manager codepath acquires the gate's lock.
                        job_manager.update_progress(job_id, current_item=format_wait_message(active))
                        # A restart ages a job waiting here by the downtime only (JobManager.requeue_interrupted_jobs).
                        job_manager.note_slot_wait(job_id)

                    from ...jobs.group_runtime import admission_options, runtime_capacity, wait_for_capacity

                    def held_by_pause():
                        return job_manager.is_pause_requested(job_id) or get_settings_manager().processing_paused

                    while True:
                        if not wait_for_capacity(
                            job_manager,
                            job_id,
                            JOB_KIND_PREVIEWS,
                            lambda: job_manager.is_cancellation_requested(job_id),
                            held_by_pause,
                        ):
                            return
                        job_manager.note_slot_wait(job_id)
                        admitted = get_job_gate().acquire(
                            priority=job.priority,
                            cancel_check=lambda: job_manager.is_cancellation_requested(job_id),
                            on_wait=_on_wait,
                            **admission_options(job_manager, job_id, JOB_KIND_PREVIEWS),
                        )
                        if not admitted:
                            break
                        _slot["held"] = True
                        if runtime_capacity(JOB_KIND_PREVIEWS)["open"] and not held_by_pause():
                            break
                        _give_back_slot()
                    if not admitted:
                        # User cancelled while the job was waiting for a
                        # slot. Transition to CANCELLED and exit — the
                        # outer finally will skip release() because
                        # _slot["held"] is still False.
                        job_manager.add_log(
                            job_id,
                            "WARNING - Job cancelled while waiting to start",
                        )
                        job_manager.cancel_job(job_id)
                        return
                    if parked_reference:
                        from ...jobs.checkpoints import read_checkpoint

                        continuation = read_checkpoint(job_manager.config_dir, job_id, parked_reference)
                    if isinstance(getattr(config, "recently_added_since", None), datetime):
                        # Read the window again now: a schedule tick while this scan waited for its slot widens the
                        # waiting scan's saved lookback instead of queueing another (_widen_recently_added_window).
                        saved = job_manager.get_job(job_id)
                        since = (
                            _recently_added_since(saved, (saved.config or {}).get("lookback_hours")) if saved else None
                        )
                        if since is not None:
                            config.recently_added_since = since
                    # Flip to RUNNING the moment the slot is acquired —
                    # library enumeration / webhook resolution IS
                    # active work (real API calls that can take a while) and
                    # the user should see that reflected in the status.
                    # PENDING is now reserved for jobs truly idle
                    # (queued at the gate, waiting retry backoff, or
                    # blocked by global pause). _on_dispatch_start is
                    # still called later when items start flowing, but
                    # it becomes a no-op after this first transition
                    # because start_job is idempotent.
                    if parked_reference or (job.config or {}).get("resource_wait"):
                        job_manager.resume_parked_job(job_id)
                    else:
                        job_manager.start_job(job_id)
                    # Retry Jobs: also flip the PARENT into chain RUNNING
                    # state so the user-visible row reflects "currently
                    # re-running" instead of "waiting in countdown". The
                    # retry Job itself is hidden via /api/jobs's is_retry
                    # filter; the parent is what the user sees.
                    _retry_parent_id = (
                        (job_manager.get_job(job_id).config or {}).get("parent_job_id")
                        if job_manager.get_job(job_id) and job_manager.get_job(job_id).config.get("is_retry")
                        else None
                    )
                    if _retry_parent_id:
                        try:
                            _parent_job = job_manager.get_job(_retry_parent_id)
                            _parent_library = (_parent_job.library_name or "") if _parent_job else ""
                            _retry_attempt_val = int(job_manager.get_job(job_id).config.get("retry_attempt", 0))
                            _max_attempts_val = int(job_manager.get_job(job_id).config.get("max_retries", 0))
                            job_manager.upsert_retry_chain_job(
                                canonical_path="",
                                basename=_parent_library,
                                attempt=_retry_attempt_val,
                                max_attempts=_max_attempts_val,
                                next_run_at=None,
                                wait_seconds=None,
                                outcome="running",
                                originating_job_id=_retry_parent_id,
                                source=(_parent_job.config or {}).get("source") if _parent_job else None,
                            )
                        except Exception as exc:
                            # WARNING (not DEBUG): operator-visible. A
                            # regression here silently leaves the parent's
                            # chip stuck on the previous attempt's state.
                            logger.warning(
                                "upsert_retry_chain_job(running) failed for parent {}: {}: {}",
                                _retry_parent_id,
                                type(exc).__name__,
                                exc,
                            )
                    job_manager.add_log(job_id, "INFO - Job started")
                    # Clear the "Queued:" message the moment we enter
                    # so the UI shows the regular startup progress as
                    # soon as the slot is acquired.
                    if not parked_reference:
                        job_manager.update_progress(
                            job_id,
                            percent=0,
                            processed_items=0,
                            total_items=0,
                            current_item="Starting: loading configuration...",
                        )
                    clear_failures()

                    # Retry Jobs (is_retry=True) write their per-file
                    # outcomes to the PARENT'S JSONL — the parent is the
                    # user-visible row, and the Files panel reads from the
                    # parent's job_id. Without this redirect a retry that
                    # successfully registers a previously-pending file would
                    # leave the parent's Files panel showing the stale
                    # ``pending_registration`` row forever.
                    _current_job_for_cfg = job_manager.get_job(job_id)
                    _file_results_target = (
                        (_current_job_for_cfg.config or {}).get("parent_job_id")
                        if _current_job_for_cfg and (_current_job_for_cfg.config or {}).get("is_retry")
                        else None
                    ) or job_id

                    # A retry's row replaces the file's earlier one, so the head's per-outcome cap must not drop it.
                    _is_retry_row = _file_results_target != job_id

                    def _file_result_cb(file_path, outcome_str, reason, worker, servers=None):
                        job_manager.record_file_result(
                            _file_results_target,
                            file_path,
                            outcome_str,
                            reason,
                            worker,
                            servers=servers,
                            uncapped=_is_retry_row,
                        )

                    # Keyed by job_id so concurrent jobs don't clobber each
                    # other's callbacks. Without this, a short job starting
                    # mid-run would overwrite the long-running job's
                    # callback, and its `finally: set_file_result_callback(None)`
                    # would silence every subsequent file result on the
                    # long-running job. Production incident: deea99db's
                    # JSONL stopped growing after 6 seconds of a ~13min run.
                    set_file_result_callback(_file_result_cb, job_id=job_id)

                    def _on_dispatch_start():
                        """Transition PENDING -> RUNNING when items are dispatched, and end start-up: the slot goes back."""
                        try:
                            job_manager.start_job(job_id)
                        finally:
                            _give_back_slot()

                    def _on_pool_available(pool):
                        """Register pool and reconcile workers with current settings.

                        The pool may have been created with stale config (e.g. 0
                        workers because the user hadn't configured GPUs yet at
                        startup).  Re-reading settings here ensures the pool
                        matches whatever the user configured in the meantime.
                        """
                        if pool is None:
                            job_manager.clear_active_worker_pool(job_id)
                            return
                        job_manager.set_active_worker_pool(job_id, pool)
                        try:
                            from ._helpers import _ensure_gpu_cache

                            fresh_settings = get_settings_manager()
                            detected_gpus = _ensure_gpu_cache()
                            # The saved settings, not the job's config: a count saved while no pool existed had
                            # nothing to resize. The pool is registered above, so a later save finds it. Read and
                            # resize under the settings lock so a save landing in between isn't undone (same lock
                            # order as the save hook: settings, then the pool's own lock).
                            with fresh_settings.locked():
                                fresh_gpus = _build_selected_gpus(fresh_settings, detected=detected_gpus)
                                from ...jobs.group_runtime import refresh_worker_groups

                                if not refresh_worker_groups(pool, config, fresh_gpus, force=True):
                                    if fresh_gpus:
                                        pool.reconcile_gpu_workers(fresh_gpus)
                                    pool.reconcile_cpu_workers(fresh_settings.cpu_threads)
                        except Exception:
                            logger.debug(
                                "Could not reconcile pool on dispatch",
                                exc_info=True,
                            )

                    def _tracker_wait(dispatcher, tracker):
                        from ...jobs.parking import park_if_unavailable

                        previous_failures = (continuation or {}).get("bookkeeping", {}).get("failures", [])
                        park_if_unavailable(
                            dispatcher,
                            tracker,
                            job_manager,
                            job_id,
                            JOB_KIND_PREVIEWS,
                            lambda: {"failures": previous_failures + get_failures()},
                        )

                    result = run_processing(
                        config,
                        selected_gpus,
                        progress_callback=progress_callback,
                        worker_callback=worker_callback,
                        item_complete_callback=_log_item_complete,
                        cancel_check=lambda: job_manager.is_cancellation_requested(job_id),
                        pause_check=lambda: (
                            job_manager.is_pause_requested(job_id) or get_settings_manager().processing_paused
                        ),
                        freeze_check=job_freeze_check(job_manager, job_id),
                        worker_pool_callback=_on_pool_available,
                        job_id=job_id,
                        on_dispatch_start=_on_dispatch_start,
                        priority=job.priority,
                        tracker_wait=_tracker_wait,
                        continuation=continuation,
                    )
                    set_file_result_callback(None, job_id=job_id)
                    # A run that dispatched nothing still holds its start-up slot; the outcome handling and any
                    # retry or follow-up job below run without one.
                    _give_back_slot()

                    # run_processing returns None when it bailed on a
                    # connection / interrupt error (logged with actionable
                    # text by the orchestrator). Without surfacing it here
                    # the job lands as a green "completed" with no output —
                    # the dashboard badge would mask a Plex outage as
                    # success. Mark FAILED so the user sees the red badge
                    # and can re-run once the upstream is back.
                    if result is None:
                        job_manager.add_log(
                            job_id,
                            "ERROR - The job stopped before it processed any file. Check the app log for the cause.",
                        )
                        job_manager.complete_job(
                            job_id,
                            error=(
                                "The job stopped before it processed any file. Plex may not be reachable. "
                                "Check the app log for the cause, then run the job again."
                            ),
                        )
                        return

                    result = result or {}
                    failures = (continuation or {}).get("bookkeeping", {}).get("failures", []) + get_failures()

                    outcome = result.get("outcome")
                    if outcome:
                        job_manager.set_job_outcome(job_id, outcome)

                    current_job = job_manager.get_job(job_id)
                    status_value = getattr(current_job.status, "value", current_job.status) if current_job else None
                    job_config = (current_job.config or {}) if current_job else {}

                    resolution = result.get("webhook_resolution", {})
                    unresolved_paths = resolution.get("unresolved_paths") or []
                    # Found and owned, but their processing failed or their node couldn't run them: their failed rows
                    # are already written with why, so they get no "not found" row or path-mapping hint, only a retry.
                    failed_paths: list[str] = resolution.get("failed_paths") or []
                    node_failed: dict[str, str] = resolution.get("node_failed") or {}
                    total_paths = resolution.get("total_paths", 0)
                    resolved_count = resolution.get("resolved_count", 0)
                    path_hints = resolution.get("path_hints") or []
                    # Audit P4 \u2014 per-path hint map. Fallback to the flat
                    # ``path_hints`` list (legacy callers may still
                    # produce it) when the map isn't present, but this
                    # is the canonical source post-unification.
                    path_hint_map: dict[str, str] = resolution.get("path_hint_map") or {}

                    if path_hints:
                        for hint in path_hints:
                            job_manager.add_log(job_id, f"INFO - {hint}")

                    # Unified-dispatch payload: the orchestrator already
                    # walked every configured server's ownership and
                    # fanned out per-server publishers. Anything left in
                    # ``unresolved_paths`` is owned by no enabled
                    # server. Per-server outcome counters in ``outcome``
                    # carry the precise breakdown \u2014 this row is the
                    # job-level summary line.
                    generic_detail = "file may not be scanned yet, or the server's path mappings (Edit server, Path mappings tab) may need adjusting"
                    # Legacy fallback: when ``path_hint_map`` isn't
                    # populated (older payloads, single-path callers
                    # that didn't bother building a map), fall back to
                    # ``path_hints[0]`` for every row. Worse than
                    # per-path correspondence but better than the
                    # generic message \u2014 and only fires when we know
                    # there's exactly one mismatch class in play.
                    legacy_single_hint = path_hints[0] if path_hints and not path_hint_map else None
                    unresolved_outcome = "unresolved_vendor"
                    unresolved_label = "Not found on any configured media server"
                    # Retry Jobs append to the PARENT's JSONL (see
                    # _file_result_cb redirect above) so the user-visible
                    # Files panel reflects the latest outcome per path.
                    _unresolved_target = (
                        job_config.get("parent_job_id") if job_config.get("is_retry") else None
                    ) or job_id
                    for upath in unresolved_paths:
                        # Audit P4: pick THIS path's hint, not slot 0
                        # of the flat list. Multi-path webhooks with
                        # different mismatches now show the right hint
                        # on each row instead of borrowing the first
                        # hint for everything.
                        per_path_detail = path_hint_map.get(upath) or legacy_single_hint or generic_detail
                        job_manager.record_file_result(
                            _unresolved_target,
                            upath,
                            unresolved_outcome,
                            f"{unresolved_label}: {per_path_detail}",
                            uncapped=_is_retry_row,
                        )
                    is_retry = job_config.get("is_retry", False)
                    retry_attempt = int(job_config.get("retry_attempt", 0))
                    max_retries = int(job_config.get("max_retries", 0))
                    # Webhook jobs inject ``webhook_retry_count`` into their
                    # config at creation time; scheduled scans, manual
                    # reruns, and recently-added scans don't. Pre-2026-05-13
                    # the per-file retry queue handled PENDING_REGISTRATION
                    # for ALL job types regardless of config — it was a
                    # separate mechanism. Post-refactor everything routes
                    # through the per-job retry path, so we must apply the
                    # same "implicit" retry budget here: fall back to the
                    # global setting when the job config doesn't carry one.
                    # A user who has explicitly set webhook_retry_count=0
                    # in settings still gets 0 retries everywhere.
                    _cfg_retry_count = job_config.get("webhook_retry_count")
                    if _cfg_retry_count is None:
                        from ...processing.retry_queue import DEFAULT_RETRY_COUNT

                        try:
                            from ..settings_manager import get_settings_manager as _gsm

                            _cfg_retry_count = _gsm().get("webhook_retry_count", DEFAULT_RETRY_COUNT)
                        except Exception:
                            _cfg_retry_count = DEFAULT_RETRY_COUNT
                    retry_count = max(0, int(_cfg_retry_count))
                    _cfg_retry_delay = job_config.get("webhook_retry_delay")
                    if _cfg_retry_delay is None:
                        try:
                            from ..settings_manager import get_settings_manager as _gsm2

                            _cfg_retry_delay = _gsm2().get("webhook_retry_delay", 30)
                        except Exception:
                            _cfg_retry_delay = 30
                    retry_delay_sec = max(10, min(300, int(_cfg_retry_delay)))
                    effective_max = max_retries or retry_count

                    # Collect every path that needs a retry — across all three
                    # failure classes:
                    #   1. ``unresolved_paths`` — Plex didn't know the file
                    #      (came from the resolution layer).
                    #   2. ``not_found_on_disk`` — Plex returned a stale path
                    #      that doesn't exist (came from per-file JSONL).
                    #   3. ``pending_registration_paths`` — file was published
                    #      but the destination server (Jellyfin/Emby) hadn't
                    #      indexed it yet, so per-item registration didn't
                    #      fire. Source: per-publisher status on JSONL rows.
                    #
                    # Pre-2026-05-13 (3) was handled by an entirely separate
                    # per-file retry chain in processing/retry_queue.py that
                    # spawned one Timer per pending file — for a 333-path
                    # Sonarr batch where 61 were pending this produced 191
                    # per-attempt child Jobs collapsed onto the dispatcher
                    # row (job 756255aa, 2026-05-12). Routing all three
                    # failure classes through one job-level retry path
                    # collapses N timers into one and gives the user a single
                    # row per dispatch.
                    not_found_on_disk: list[str] = []
                    pending_registration_paths: list[str] = []

                    # Chapters distinguish the attempt's outcome from retry eligibility. Older publisher rows
                    # retain their status-based policy through the same helper used by the attempts API.
                    from media_preview_generator.processing.retry_queue import (
                        CHAPTER_PUBLISHER_STATUSES,
                        publisher_needs_retry,
                    )

                    # Retry children write their per-file outcomes to the
                    # PARENT's JSONL (see _file_result_cb redirect above).
                    # When THIS run is a retry, the retry-decision scan must
                    # read the parent's JSONL too — otherwise we'd see an
                    # empty list and incorrectly mark the chain "completed"
                    # even when files are still pending. Verified live:
                    # chain ae4bb6aa marked COMPLETED while JellyTest still
                    # reported published_pending_registration × 4.
                    _retry_scan_target = job_config.get("parent_job_id") if job_config.get("is_retry") else None
                    _retry_scan_target = _retry_scan_target or job_id
                    # While scanning for retry-eligible paths, also tally a
                    # per-server pending count. The reason-building blocks
                    # below use it to produce log lines like
                    # "Retry 1/3: JellyTest needs another attempt × 4, next retry in 120s"
                    # so the operator sees the actual blocker — and the
                    # frontend can derive the chain-summary subtitle from
                    # the /attempts response that mirrors this data.
                    pending_by_server: dict[str, int] = {}
                    # Subset of pending_by_server waiting on chapters rather than on the server indexing the file.
                    chapter_waits_by_server: dict[str, int] = {}
                    # Why each server's files wait, so the retry log can say it (#451).
                    wait_reasons_by_server: dict[str, dict[str, int]] = {}
                    # Each file's latest result across the chain, for how the chain head's row ends.
                    chain_successes = 0
                    chain_failed = 0
                    for fr in job_manager.get_file_results(_retry_scan_target, dedup_by_path=True):
                        file_path = fr.get("file")
                        if not file_path:
                            continue
                        if fr.get("outcome") in SUCCESS_OUTCOME_KEYS:
                            chain_successes += 1
                        elif fr.get("outcome") == "failed":
                            chain_failed += 1
                        if fr.get("outcome") == "skipped_file_not_found":
                            not_found_on_disk.append(file_path)
                        else:
                            servers = fr.get("servers") or []
                            pending_servers = [s for s in servers if publisher_needs_retry(s)]
                            if pending_servers:
                                pending_registration_paths.append(file_path)
                                for _server in pending_servers:
                                    _name = _server.get("name") or "?"
                                    pending_by_server[_name] = pending_by_server.get(_name, 0) + 1
                                    if _server.get("status") in CHAPTER_PUBLISHER_STATUSES:
                                        chapter_waits_by_server[_name] = chapter_waits_by_server.get(_name, 0) + 1
                                    _reasons = wait_reasons_by_server.setdefault(_name, {})
                                    _why = _server_wait_reason(_server)
                                    _reasons[_why] = _reasons.get(_why, 0) + 1

                    # For retries, start with unresolved webhook paths and add
                    # the webhook path of each file that wasn't found on disk
                    # (resubmitted as the webhook sent it, so it resolves again
                    # from scratch and keeps its item-id hint). Pending-registration
                    # paths are appended directly (already the canonical path
                    # on disk; the fast path in process_canonical_path skips
                    # files whose outputs+sidecars are fresh).
                    #
                    # A not-found file this job didn't dispatch has no webhook
                    # path and isn't resubmitted: a scan's own not-found files,
                    # which its retry reads in the chain head's rows, used to
                    # make that retry resubmit every path it had (55b098af).
                    #
                    # webhook_paths lives on the JOB's config dict, not on
                    # global settings — older code read settings.get(...)
                    # which would silently inherit stale paths from any
                    # past job that ever wrote the key globally.
                    input_by_canonical: dict[str, str] = resolution.get("input_by_canonical") or {}
                    webhook_inputs = job_config.get("webhook_paths") or []
                    stale_inputs: list[str] = []
                    for nf in not_found_on_disk:
                        wp = input_by_canonical.get(nf) or (nf if nf in webhook_inputs else None)
                        if wp and wp not in stale_inputs:
                            stale_inputs.append(wp)
                    retry_paths = list(unresolved_paths)
                    for wp in stale_inputs:
                        if wp not in retry_paths:
                            retry_paths.append(wp)
                    for pp in pending_registration_paths:
                        if pp not in retry_paths:
                            retry_paths.append(pp)
                    for np_ in (*failed_paths, *node_failed):
                        if np_ not in retry_paths:
                            retry_paths.append(np_)
                    # A Regenerate job's retry regenerates only the files that never got output this run. A file that
                    # only waits on a server or on chapters was already regenerated, so its retry checks it normally.
                    # Pending paths are the canonical paths a retry's items carry; the others are webhook inputs.
                    no_output = {*unresolved_paths, *stale_inputs, *failed_paths, *node_failed}
                    regenerated_paths = [
                        pp
                        for pp in pending_registration_paths
                        if pp not in no_output and input_by_canonical.get(pp, pp) not in no_output
                    ]

                    def _spawn_retry_job(paths, attempt, retry_reason=None):
                        """Create and start a retry job for unresolved webhook paths.

                        ``retry_reason`` is the structured ``{unresolved,
                        stale_paths, pending_by_server}`` dict captured at
                        spawn time and persisted on the child's config so
                        the modal's "Retried Nx because…" banner survives
                        chain success — the live ``publishers`` snapshot
                        gets refreshed by ``merge_chain_publishers_best_per_path``
                        once the chain succeeds (job ``4ad23f43``,
                        2026-05-15: chain completed but the modal banner
                        was blank because every snapshot showed
                        ``published``/``skipped_output_exists``).
                        """
                        # Drop the legacy "Sonarr: " / "Radarr: " prefix from the
                        # parent name — the source chip on the row carries the
                        # trigger label now, so the prefix is duplicate noise.
                        # The "Retry:" prefix stays — it tells the user this row
                        # is a retry, not the original.
                        #
                        # Inherit the parent job's library_name so retry rows
                        # read identically to their parent (e.g. parent
                        # "Chelsea vs Nottingham Forest" → retry
                        # "Retry: Chelsea vs Nottingham Forest"). Webhooks
                        # build the parent's library_name from the structured
                        # payload (Sonarr series + episode title, Radarr movie
                        # title) which is the human-readable form; the legacy
                        # raw-basename fallback only applies when no parent
                        # title can be recovered. Strips any existing "Retry: "
                        # to avoid stacking on a retry-of-a-retry.
                        parent_id = job_config.get("parent_job_id") or job_id
                        # One live retry per parent and attempt: a second one would run the same files twice.
                        for existing in job_manager.get_all_jobs():
                            existing_cfg = existing.config or {}
                            if (
                                existing.status in (JobStatus.PENDING, JobStatus.RUNNING)
                                and existing_cfg.get("is_retry")
                                and existing_cfg.get("parent_job_id") == parent_id
                                and existing_cfg.get("retry_attempt") == attempt
                            ):
                                return existing.id
                        basenames = [os.path.basename(p) for p in paths]
                        parent_library = (current_job.library_name or "") if current_job else ""
                        if parent_library.startswith("Retry: "):
                            parent_library = parent_library[len("Retry: ") :]
                        if not parent_library:
                            parent_library = basenames[0] if len(paths) == 1 else f"{len(paths)} files"
                        retry_library_name = _retry_job_label(parent_library, paths)
                        # the slow backoff schedule (1m, 2m, 5m, 15m, 60m).
                        # The old formula `30 * 2^(n-1)` capped at 5min spaced
                        # 3 attempts inside ~3.5 minutes — far too tight for
                        # "Plex hasn't scanned the file yet", which routinely
                        # takes minutes. Users would see 4 retry jobs in the
                        # History, all failing for the same reason. The user-
                        # tunable webhook_retry_delay (default 30) scales
                        # the schedule so manual tuning still works.
                        backoff_delay = scaled_backoff_delay(attempt, retry_delay_sec)
                        scheduled_at = (datetime.now(UTC) + timedelta(seconds=backoff_delay)).isoformat()
                        parent_priority = current_job.priority if current_job else 2
                        # K1: preserve the originating server triple so retry
                        # jobs stay scoped to whichever server fired the
                        # webhook. The TOP-LEVEL server_id flows through to
                        # the retry Job's row so the dashboard renders the
                        # right source pill. CONFIG.server_id is the
                        # publish-pin (worker reads it as
                        # ``server_id_filter``) and is handled separately
                        # below (the explicit-pin discrimination).
                        parent_server_id = current_job.server_id if current_job else None
                        parent_server_name = current_job.server_name if current_job else None
                        parent_server_type = current_job.server_type if current_job else None
                        # The EXPLICIT publish-pin (vs source attribution).
                        # Webhooks set the top-level server_id for display
                        # but leave config.server_id unset when the dispatch
                        # should fan out to all owning servers (the Plex
                        # ``media.added`` cross-vendor publish path).
                        # Manual reprocess and multi-Plex pinned jobs DO
                        # set config.server_id — those should keep the pin
                        # on retry so the user-targeted server is the only
                        # one re-attempted. Live evidence the
                        # distinction matters: chain ``2f7132d5`` (Plex
                        # source webhook) had Jellyfin
                        # ``published_pending_registration`` on the initial
                        # dispatch; the old code inherited ``parent_server_id``
                        # straight into the retry's config which pinned the
                        # worker to Plex (already done) and never re-attempted
                        # Jellyfin's registration.
                        parent_explicit_pin = (current_job.config or {}).get("server_id") if current_job else None
                        retry_child_config = {
                            "is_retry": True,
                            "parent_job_id": parent_id,
                            "retry_attempt": attempt,
                            "max_retries": effective_max,
                            "retry_delay": backoff_delay,
                            "scheduled_at": scheduled_at,
                            "path_count": len(paths),
                            "webhook_basenames": basenames[:20],
                        }
                        if retry_reason is not None:
                            retry_child_config["retry_reason"] = retry_reason
                        # A retry of a results versions redo belongs to it: the chain's last job marks it done.
                        if job_config.get(REDO_MARKER):
                            retry_child_config[REDO_MARKER] = job_config[REDO_MARKER]
                        rj = job_manager.create_job(
                            library_name=retry_library_name,
                            config=retry_child_config,
                            priority=parent_priority,
                            server_id=parent_server_id,
                            server_name=parent_server_name,
                            server_type=parent_server_type,
                        )
                        selected_libs = settings.get("selected_libraries", []) or []
                        if not isinstance(selected_libs, list):
                            selected_libs = []
                        selected_libs = [str(x).strip() for x in selected_libs if str(x).strip()]
                        retry_async_config = {
                            "selected_libraries": selected_libs,
                            "sort_by": "newest",
                            "webhook_paths": paths,
                            "webhook_retry_count": effective_max,
                            "webhook_retry_delay": retry_delay_sec,
                        }
                        if current_job and (current_job.config or {}).get("source"):
                            retry_async_config["source"] = current_job.config["source"]
                        # What the job asked for: a Regenerate job's retry regenerates too (bar the files it already
                        # regenerated), and an upgrade's retry still removes the replaced release's previews.
                        for key in ("force_generate", "regenerate_thumbnails", "webhook_deleted_paths", "redo_older"):
                            if job_config.get(key):
                                retry_async_config[key] = job_config[key]
                        if regenerated_paths and (
                            retry_async_config.get("force_generate") or retry_async_config.get("regenerate_thumbnails")
                        ):
                            retry_async_config["regenerated_paths"] = regenerated_paths
                        # K1: thread server_id through so the retry's worker
                        # builds Config from the right per-server view.
                        # CRITICAL: only inherit the publish-pin when the
                        # parent had an EXPLICIT pin in its config. The
                        # top-level ``parent_server_id`` reflects WHICH
                        # SERVER FIRED the webhook (source attribution);
                        # the parent's ``config.server_id`` reflects
                        # WHICH SERVER TO PUBLISH TO (explicit operator/
                        # multi-Plex pin). Plex ``media.added`` webhooks
                        # set top-level but leave config unpinned so the
                        # initial dispatch fans out — the retry must
                        # match that semantics, otherwise pending
                        # registrations on Jellyfin/Emby get
                        # un-retried while the retry uselessly re-runs
                        # against the already-done Plex (chain
                        # ``2f7132d5``, 2026-05-13).
                        if parent_explicit_pin:
                            retry_async_config["server_id"] = parent_explicit_pin
                        # A multi-server pick has no single pin; the retry keeps the picked servers as its allow-list
                        # so a file shared with an unpicked server isn't published there.
                        if job_config.get("libraries"):
                            retry_async_config["libraries"] = job_config["libraries"]
                        # Preserve vendor-webhook hints on the retry so the
                        # retry takes the orchestrator's hint short-circuit
                        # (skipping a slow Plex resolution roundtrip) instead
                        # of silently falling back to the legacy resolution
                        # path. Audit #2 / round-1 fix: without this, retries
                        # of a Jellyfin-only webhook would 500 in plex_server()
                        # because Plex isn't configured.
                        parent_hints_raw = (current_job.config or {}).get("webhook_item_id_hints")
                        if parent_hints_raw:
                            retained = {p: parent_hints_raw[p] for p in paths if p in parent_hints_raw}
                            if retained:
                                retry_async_config["webhook_item_id_hints"] = retained
                        # Mutate the PARENT Job into chain mode so the user-
                        # visible row shows the "Retry N/M" chip + countdown.
                        # The retry Job itself (rj) is hidden via the /api/jobs
                        # is_retry filter — the parent is the single lifecycle
                        # row the user sees. The chain state machine:
                        #   scheduled → parent.status PENDING + retry_eta
                        #   running   → parent.status RUNNING (set when rj
                        #               acquires the gate, below)
                        #   completed → parent.status COMPLETED (set at end
                        #               of rj when no more pending)
                        #   exhausted → parent.status FAILED, or COMPLETED with a
                        #               warning when any file of the chain
                        #               succeeded (set at end of rj when max
                        #               attempts hit)
                        #
                        # ``source`` comes from the chain head (``parent_id``)
                        # not from ``current_job`` — when this spawner runs
                        # inside an already-active retry continuation,
                        # current_job is the retry child; older retry children
                        # may not carry the trigger label in their config.
                        _chain_head_for_source = job_manager.get_job(parent_id) if parent_id != job_id else current_job
                        _chain_head_source = (
                            (_chain_head_for_source.config or {}).get("source") if _chain_head_for_source else None
                        )
                        try:
                            job_manager.upsert_retry_chain_job(
                                canonical_path="",
                                basename=parent_library,
                                attempt=attempt,
                                max_attempts=effective_max,
                                next_run_at=scheduled_at,
                                wait_seconds=backoff_delay,
                                outcome="scheduled",
                                originating_job_id=parent_id,
                                server_id=parent_server_id,
                                server_name=parent_server_name,
                                server_type=parent_server_type,
                                source=_chain_head_source,
                            )
                        except Exception as exc:
                            # Best-effort: chain-state mutation failures must
                            # not block the retry from being scheduled. The
                            # retry Job still runs; the parent's chip just
                            # won't tick down. Log at WARNING so operators
                            # see a chain-state regression in normal logs —
                            # DEBUG would hide a silently-broken chip.
                            logger.warning(
                                "upsert_retry_chain_job(scheduled) failed for parent {}: {}: {}",
                                parent_id,
                                type(exc).__name__,
                                exc,
                            )
                        _start_job_async(rj.id, retry_async_config)
                        return rj.id

                    spawned_retry_id = None
                    # A stop kills this run's files, so no retry is queued from it: the job stays RUNNING
                    # (JobManager.complete_job) and the next start revives it.
                    if (
                        retry_paths
                        and not (result.get("cancelled") or status_value == "cancelled")
                        and not is_shutting_down()
                    ):
                        # Single source of truth for the retry trigger
                        # data. Both the WARNING log line below AND the
                        # spawned child's persisted ``config["retry_reason"]``
                        # are derived from this dict — guarantees the two
                        # views can't drift, and lets the modal render
                        # "Retried Nx because…" off persisted data after
                        # the chain succeeds (when the live publishers
                        # snapshot has been refreshed away from
                        # ``published_pending_registration``).
                        retry_reason = {
                            "unresolved": len(unresolved_paths),
                            "stale_paths": len(stale_inputs),
                            "pending_by_server": dict(pending_by_server),
                            "chapter_waits_by_server": dict(chapter_waits_by_server),
                        }
                        if wait_reasons_by_server:
                            retry_reason["wait_reasons_by_server"] = wait_reasons_by_server
                        if failed_paths:
                            retry_reason["failed"] = len(failed_paths)
                        if node_failed:
                            retry_reason["node_failed"] = len(node_failed)

                        if is_retry and retry_attempt < effective_max:
                            next_attempt = retry_attempt + 1
                            spawned_retry_id = _spawn_retry_job(retry_paths, next_attempt, retry_reason=retry_reason)
                            next_delay = scaled_backoff_delay(next_attempt, retry_delay_sec)
                            reason_parts = []
                            if unresolved_paths:
                                reason_parts.append(f"{len(unresolved_paths)} unresolved")
                            if failed_paths:
                                reason_parts.append(f"{len(failed_paths)} failed")
                            reason_parts.extend(_node_failure_clauses(node_failed))
                            if stale_inputs:
                                reason_parts.append(f"{len(stale_inputs)} stale path(s)")
                            if pending_by_server:
                                reason_parts.append(_pending_server_clauses(pending_by_server, wait_reasons_by_server))
                            reason = " + ".join(reason_parts) or "issues"
                            # WARNING (not INFO): a retry being scheduled
                            # means something on this run didn't resolve.
                            # Bumped from INFO so the Job log viewer
                            # surfaces it in warn color — chains that need
                            # 3 retries on Jellyfin indexing are now
                            # visually distinct from routine dispatch
                            # progress lines.
                            job_manager.add_log(
                                job_id,
                                f"WARNING - Retry {retry_attempt}/{effective_max}: {reason}, next retry in {next_delay}s",
                            )
                        elif not is_retry and effective_max > 0:
                            spawned_retry_id = _spawn_retry_job(retry_paths, 1, retry_reason=retry_reason)
                            first_delay = scaled_backoff_delay(1, retry_delay_sec)
                            reason_parts = []
                            if unresolved_paths:
                                reason_parts.append(f"{len(unresolved_paths)} not found on any server")
                            if failed_paths:
                                reason_parts.append(f"{len(failed_paths)} failed")
                            reason_parts.extend(_node_failure_clauses(node_failed))
                            if stale_inputs:
                                reason_parts.append(f"{len(stale_inputs)} stale path(s)")
                            if pending_by_server:
                                reason_parts.append(_pending_server_clauses(pending_by_server, wait_reasons_by_server))
                            reason = ", ".join(reason_parts) or "issues"
                            # WARNING (not INFO): same rationale as the
                            # is_retry branch above — the original dispatch
                            # didn't fully resolve and a retry is now
                            # scheduled. Operator-visible signal.
                            job_manager.add_log(
                                job_id,
                                f"WARNING - {reason}, retry scheduled in {first_delay}s (retry 1 of {effective_max})",
                            )

                    # Terminal chain transition: this is a retry Job, it
                    # didn't spawn another retry, and the parent Job is
                    # the user-visible chain row. Mark the parent terminal:
                    #   - retry_paths empty → chain finished → parent COMPLETED
                    #     (with a warning for files no retry covered; FAILED when
                    #     that warning is set and none of the chain's files succeeded)
                    #   - retry_paths non-empty but max attempts hit →
                    #     chain exhausted → parent FAILED when none of the
                    #     chain's files succeeded, else COMPLETED with a warning
                    # Cancellation is handled in the next block.
                    if (
                        is_retry
                        and not spawned_retry_id
                        and not is_shutting_down()
                        and not (result.get("cancelled") or status_value == "cancelled")
                    ):
                        _chain_parent_id = job_config.get("parent_job_id")
                        if _chain_parent_id:
                            _chain_parent = job_manager.get_job(_chain_parent_id)
                            if _chain_parent is not None:
                                if retry_paths:
                                    _chain_outcome = "exhausted"
                                    _chain_reason = (
                                        f"{_gave_up_text(len(retry_paths), effective_max)} "
                                        "Check the Files panel for the affected paths."
                                    )
                                else:
                                    _chain_outcome = "completed"
                                    # Rows stop at the per-outcome cap; the head's own tally doesn't. A file past the
                                    # cap has no row, so no retry ran it: it is still as the head's run left it.
                                    _head_tally = _chain_parent.progress.outcome or {}
                                    _row_cap = job_manager._FILE_RESULTS_PER_OUTCOME_CAP
                                    _chain_reason = _chain_leftover_warning(
                                        len(not_found_on_disk)
                                        + max(0, _head_tally.get("skipped_file_not_found", 0) - _row_cap),
                                        chain_failed + max(0, _head_tally.get("failed", 0) - _row_cap),
                                    )

                                # Refresh the chain head's publishers snapshot
                                # from the parent's JSONL. Walks every attempt
                                # (not just the latest) and picks the BEST
                                # status per (server, path) — see
                                # ``merge_chain_publishers_best_per_path`` for
                                # the precedence table + the bug it fixes.
                                # Pre-fix this used ``dedup_by_path=True`` and
                                # took the latest row, which silently
                                # overwrote Plex/Emby ``published`` with the
                                # retry's no-op ``skipped_output_exists`` and
                                # the modal displayed "already existed"
                                # everywhere for freshly-generated previews.
                                _chain_publishers = None
                                _chapter_rows_truncated = False
                                try:
                                    from ...jobs.orchestrator import merge_chain_publishers_best_per_path

                                    _chain_file_results = list(
                                        job_manager.get_file_results(_chain_parent_id, dedup_by_path=False)
                                    )
                                    _chapter_rows_truncated = any(
                                        row.get("outcome") == "truncated:chapter_incomplete"
                                        for row in _chain_file_results
                                    )
                                    _chain_publishers = (
                                        merge_chain_publishers_best_per_path(_chain_file_results) or None
                                    )
                                except Exception as exc:
                                    logger.debug(
                                        "Could not aggregate publishers for chain {}: {}: {}",
                                        _chain_parent_id,
                                        type(exc).__name__,
                                        exc,
                                    )

                                chapter_warning = _chapter_completion_warning(
                                    _chain_publishers,
                                    include_pending=not bool(retry_paths),
                                    truncated=_chapter_rows_truncated,
                                )
                                if chapter_warning:
                                    _chain_reason = " ".join(part for part in (_chain_reason, chapter_warning) if part)

                                try:
                                    job_manager.upsert_retry_chain_job(
                                        canonical_path="",
                                        basename=(_chain_parent.library_name or ""),
                                        attempt=retry_attempt,
                                        max_attempts=effective_max,
                                        next_run_at=None,
                                        wait_seconds=None,
                                        outcome=_chain_outcome,
                                        originating_job_id=_chain_parent_id,
                                        reason=_chain_reason,
                                        source=(_chain_parent.config or {}).get("source"),
                                        publishers=_chain_publishers,
                                        successes=max(chain_successes, count_successes(_chain_parent.progress.outcome)),
                                    )
                                except Exception as exc:
                                    # WARNING (not DEBUG): a terminal-state
                                    # upsert failure leaves the chain head
                                    # stuck PENDING/RUNNING forever even
                                    # though no further retries will fire.
                                    logger.warning(
                                        "upsert_retry_chain_job({}) failed for parent {}: {}: {}",
                                        _chain_outcome,
                                        _chain_parent_id,
                                        type(exc).__name__,
                                        exc,
                                    )

                    if result.get("cancelled") or status_value == "cancelled":
                        job_manager.add_log(job_id, "WARNING - Job cancelled by user")
                        job_manager.cancel_job(job_id)
                    else:
                        error_parts = []

                        if failures:
                            job_manager.add_log(
                                job_id,
                                f"WARNING - {len(failures)} file(s) failed during processing",
                            )
                            for i, f in enumerate(failures, 1):
                                wt = f"[{f['worker_type']}] " if f.get("worker_type") else ""
                                job_manager.add_log(
                                    job_id,
                                    f"ERROR - {i}. {wt}exit={f['exit_code']} | {f['reason']} | {f['file']}",
                                )

                        # Not logged clause by clause: the joined summary below is the job log's one line for them.
                        error_parts.extend(
                            _file_problem_clauses(
                                len(failures), outcome, retry_scheduled=bool(spawned_retry_id and stale_inputs)
                            )
                        )

                        chapter_warning = _chapter_completion_warning(
                            current_job.publishers if current_job else None,
                            include_pending=not bool(spawned_retry_id),
                        )
                        if chapter_warning:
                            error_parts.append(chapter_warning)

                        if spawned_retry_id:
                            error_parts.append(f"{len(retry_paths)} path(s) sent for retry")
                            # Only this key: replacing the config from the snapshot read above could put back a key
                            # another thread changed since.
                            job_manager.merge_job_config(
                                job_id,
                                {
                                    "resolution_summary": {
                                        "total": total_paths,
                                        "resolved": resolved_count,
                                        "unresolved": len(unresolved_paths),
                                        "not_found_on_disk": len(not_found_on_disk),
                                        "retry_job_ids": [spawned_retry_id],
                                    }
                                },
                            )
                        elif unresolved_paths:
                            if is_retry:
                                error_parts.append(f"Could not find on any server after {effective_max} attempt(s)")
                            else:
                                error_parts.append(f"{len(unresolved_paths)} item(s) not found on any server")

                        # A server a scan couldn't list is worth saying whatever else the job reports.
                        enumeration_warning = (result or {}).get("warning")
                        if error_parts and enumeration_warning:
                            error_parts.append(enumeration_warning)

                        if error_parts:
                            if total_paths > 0 and resolved_count < total_paths:
                                error_msg = f"{resolved_count}/{total_paths} processed; " + _join_error_clauses(
                                    error_parts
                                )
                            else:
                                error_msg = _join_error_clauses(error_parts)
                            job_manager.add_log(job_id, f"WARNING - {error_msg}")
                            classification = _classify_job_completion(
                                failures=failures,
                                outcome=outcome,
                                is_retry=is_retry,
                                retry_paths=retry_paths,
                                spawned_retry_id=spawned_retry_id,
                                total_paths=total_paths,
                                resolved_count=resolved_count,
                            )
                            if classification == "error":
                                job_manager.complete_job(job_id, error=error_msg)
                            else:
                                job_manager.complete_job(job_id, warning=error_msg)
                        else:
                            # files that ended in skipped_not_indexed get an
                            # amber badge, not a green "Completed". A job that
                            # queued a retry never gets here (its error_parts
                            # name the retry), so these files get no retry
                            # from this job: say so instead of promising one.
                            not_indexed_count = (outcome or {}).get("skipped_not_indexed", 0) if outcome else 0
                            if not_indexed_count > 0:
                                msg = _not_indexed_message(
                                    not_indexed_count,
                                    is_retry=is_retry,
                                    retry_attempt=retry_attempt,
                                    effective_max=effective_max,
                                )
                                if enumeration_warning:
                                    msg = _join_error_clauses([msg, enumeration_warning])
                                job_manager.add_log(job_id, f"WARNING - {msg}")
                                job_manager.complete_job(job_id, warning=msg)
                            elif is_retry:
                                _level, _msg = _retry_completion_message(
                                    retry_paths=retry_paths,
                                    spawned_retry_id=spawned_retry_id,
                                    pending_by_server=pending_by_server,
                                    effective_max=effective_max,
                                )
                                job_manager.add_log(job_id, f"{_level} - {_msg}")
                                if _level == "WARNING":
                                    job_manager.complete_job(job_id, warning=_msg)
                                else:
                                    job_manager.complete_job(job_id)
                            else:
                                # ``result["warning"]`` flows up from
                                # ``run_processing`` when the multi-server
                                # full-scan path collected enumeration
                                # warnings (e.g. Jellyfin /Items timed
                                # out and the library was skipped). Job
                                # b6deeac3 reproducer: without this
                                # branch a failed enumeration ended as
                                # plain green "completed", misleading
                                # the user into thinking nothing went
                                # wrong despite zero items processed.
                                if enumeration_warning:
                                    job_manager.add_log(job_id, f"WARNING - {enumeration_warning}")
                                    job_manager.complete_job(job_id, warning=enumeration_warning)
                                else:
                                    job_manager.add_log(job_id, "INFO - Job completed successfully")
                                    job_manager.complete_job(job_id)
            finally:
                # Release the per-job failure bucket before the scope exits
                # so the dict entry doesn't linger after the job ends.
                clear_failures()
                _job_scope.close()
                settled_job = job_manager.get_job(job_id)
                if settled_job and settled_job.status in (JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELLED):
                    job_manager.clear_pause_flag(job_id)
                    job_manager.clear_cancellation_flag(job_id)
                job_manager.clear_active_worker_pool(job_id)
                if not job_manager.get_running_jobs():
                    job_manager.clear_worker_statuses()

                import shutil

                if config.working_tmp_folder and os.path.isdir(config.working_tmp_folder):
                    try:
                        logger.debug("Cleaning up working temp folder: {}", config.working_tmp_folder)
                        shutil.rmtree(config.working_tmp_folder)
                        logger.debug("Cleaned up working temp folder: {}", config.working_tmp_folder)
                    except Exception as cleanup_error:
                        logger.warning(
                            "Could not clean up the working temp folder at {} ({}). "
                            "Leftover scratch files won't affect future jobs but will use disk space: "
                            "you can safely delete this folder manually if it grows too large.",
                            config.working_tmp_folder,
                            cleanup_error,
                        )
                elif config.working_tmp_folder:
                    logger.debug("Working temp folder already absent, skipping cleanup: {}", config.working_tmp_folder)

        except JobParked:
            return True
        except Exception as e:
            logger.exception(
                "Job {} failed with an unexpected error. "
                "The job is marked failed on the Dashboard; you can re-run it from there once the cause "
                "is fixed. The full traceback is included above; if the cause isn't obvious, please open "
                "a GitHub issue with these lines.",
                job_id,
            )
            if job_manager is None:
                job_manager = get_job_manager()
            job_manager.add_log(job_id, f"ERROR - Job failed: {e}")
            job_manager.complete_job(job_id, error=str(e))
        finally:
            # A run that never reached the dispatcher (early failure, nothing to dispatch) still holds its start-up
            # slot; release_slot is a no-op once ``_on_dispatch_start`` has given it back.
            _give_back_slot()
            set_file_result_callback(None, job_id=job_id)
            from ...jobs.worker import unregister_job_thread

            unregister_job_thread()
            if log_handler_id is not None:
                try:
                    logger.complete()
                    logger.remove(log_handler_id)
                except (ValueError, TypeError):
                    logger.debug("Could not remove job log handler", exc_info=True)

    def run_job():
        nonlocal config_overrides
        try:
            while run_job_once():
                current = get_job_manager().get_job(job_id)
                if current is None or current.status != JobStatus.PENDING:
                    break
                config_overrides = {
                    key: value for key, value in (current.config or {}).items() if key not in _RUNNER_STATE_KEYS
                }
        finally:
            finish_admission(job_id, admission_owner)
            with _inflight_lock:
                _inflight_jobs.discard(job_id)

    try:
        thread = threading.Thread(target=run_job, daemon=True)
        thread.start()
    except BaseException:
        finish_admission(job_id, admission_owner)
        with _inflight_lock:
            _inflight_jobs.discard(job_id)
        raise


def _previews_since_epoch() -> float | None:
    """When the previews version was last bumped, as epoch seconds; None when it is not recorded or unreadable."""
    entry = read_state().get("previews")
    if entry is None:
        return None
    try:
        since = datetime.fromisoformat(entry.since)
    except ValueError:
        return None
    return (since if since.tzinfo else since.replace(tzinfo=UTC)).timestamp()


def _recently_added_since(job, lookback_hours) -> datetime | None:
    """When a scheduled "Recently added" scan's window starts: the schedule's lookback before the job was created.

    The scan lists from there to when it runs (``run_processing``, after the job gate), so a run that waited for a slot,
    or was revived after a restart, still lists everything added in the hour(s) before the schedule fired.

    Args:
        job: The Recently Added job.
        lookback_hours: The schedule's window, in hours.

    Returns:
        The window's start (UTC), or None when ``lookback_hours`` isn't a number.
    """
    try:
        hours = float(lookback_hours)
    except (TypeError, ValueError):
        return None
    try:
        created = datetime.fromisoformat(str(job.created_at).replace("Z", "+00:00"))
        if created.tzinfo is None:
            created = created.replace(tzinfo=UTC)
    except (AttributeError, TypeError, ValueError):
        created = datetime.now(UTC)
    return created - timedelta(hours=hours)


def _start_recently_added_job_async(
    *,
    schedule_id: str,
    server_id: str | None,
    library_ids: list[str] | None,
    lookback_hours: float,
    library_name: str,
    priority: int | None = None,
    follow_up_kinds: list[str] | None = None,
    make_previews: bool = True,
) -> str:
    """Coalesce only never-started requests for the same schedule and scope."""
    with _recently_added_creation_lock:
        return _create_recently_added_job(
            schedule_id=schedule_id,
            server_id=server_id,
            library_ids=library_ids,
            lookback_hours=lookback_hours,
            library_name=library_name,
            priority=priority,
            follow_up_kinds=follow_up_kinds,
            make_previews=make_previews,
        )


def _create_recently_added_job(
    *,
    schedule_id: str,
    server_id: str | None,
    library_ids: list[str] | None,
    lookback_hours: float,
    library_name: str,
    priority: int | None = None,
    follow_up_kinds: list[str] | None = None,
    make_previews: bool = True,
) -> str:
    """Create the Job for a scheduled "Recently Added" scan and start it through the preview runner.

    The scan is a preview job like any other (:func:`_start_job_async`): it waits for a JobGate slot, shows in the
    Jobs UI, can be paused and cancelled, writes a Files-panel row per file, retries the files a server hasn't indexed
    yet, and is revived after a restart. ``run_processing`` runs it as a Recently Added scan
    (:func:`~media_preview_generator.jobs.orchestrator._run_recently_added_multi_server`) because its config carries
    ``lookback_hours``; the Intro & Credits follow-ups for its files are queued from there.

    Before, it ran inline on the APScheduler thread (no gate, no Job row), then on a thread of its own with no file
    rows or retries; a restart revived it through the preview runner, which refused it as a webhook job without paths,
    so it ended green having done nothing.

    A tick while the schedule's last scan hasn't started yet queues nothing: that scan lists up to when it starts, so it
    already covers this tick's window (widened to it when this tick looks further back).

    ``follow_up_kinds`` limits the Intro & Credits / loudness jobs queued for its files (None = both, as for webhooks).
    ``make_previews=False`` makes it a list-only scan: it queues those follow-ups and generates no previews.

    Returns the new Job's UUID, or the waiting one's.
    """
    job_manager = get_job_manager()
    resolved_priority = parse_priority(priority) if priority is not None else incoming_job_priority()
    waiting = _waiting_recently_added_job(
        job_manager,
        schedule_id,
        server_id=server_id,
        library_ids=library_ids,
        priority=resolved_priority,
        follow_up_kinds=follow_up_kinds,
        make_previews=make_previews,
    )
    if waiting is not None:
        _widen_recently_added_window(job_manager, waiting, lookback_hours)
        logger.info(
            "Schedule {}: its Recently Added scan {} hasn't started yet and covers this tick; not queueing another",
            schedule_id,
            waiting.id[:8],
        )
        return waiting.id
    # An explicit High/Low pin on the schedule wins; an unset one falls back
    # to the global "Incoming job priority" setting (issue #285) so Recently
    # Added sweeps overtake full scans by default, same as webhooks. Either
    # way the value reaches the gate, which admits at job.priority.
    scan_config: dict[str, object] = {
        "source": RECENTLY_ADDED_JOB_SOURCE,
        "parent_schedule_id": schedule_id,
        # The publish pin as well as the servers scanned: a scan pinned to one Plex server must not fan out to
        # every server owning the file (issue #259).
        "server_id": server_id,
        "library_ids": library_ids,
        "lookback_hours": lookback_hours,
    }
    if follow_up_kinds is not None:
        scan_config["follow_up_kinds"] = list(follow_up_kinds)
    if not make_previews:
        scan_config["make_previews"] = False
    job = job_manager.create_job(
        library_name=library_name,
        config=scan_config,
        server_id=server_id,
        parent_schedule_id=schedule_id,
        priority=resolved_priority,
    )
    _start_job_async(job.id, dict(job.config))
    return job.id


def _waiting_recently_added_job(
    job_manager,
    schedule_id: str,
    *,
    server_id: str | None = None,
    library_ids: list[str] | None = None,
    priority: int | None = None,
    follow_up_kinds: list[str] | None = None,
    make_previews: bool = True,
):
    """The schedule's Recently Added scan that is queued and hasn't started (a revived one that had started isn't)."""
    for job in job_manager.get_pending_jobs():
        cfg = job.config or {}
        if (
            not job.started_at
            and job.kind == JOB_KIND_PREVIEWS
            and not cfg.get("parked_checkpoint")
            and cfg.get("source") == RECENTLY_ADDED_JOB_SOURCE
            and cfg.get("parent_schedule_id") == schedule_id
            and (priority is None or job.priority == priority)
            and cfg.get("follow_up_kinds") == (list(follow_up_kinds) if follow_up_kinds is not None else None)
            and cfg.get("make_previews", True) == make_previews
            and (cfg.get("server_id") or None) == (server_id or None)
            and sorted(str(value) for value in (cfg.get("library_ids") or []))
            == sorted(str(value) for value in (library_ids or []))
        ):
            return job
    return None


def _widen_recently_added_window(job_manager, job, lookback_hours: float) -> None:
    """Make a waiting scan's window start no later than ``lookback_hours`` before now (``_recently_added_since``)."""
    since = _recently_added_since(job, (job.config or {}).get("lookback_hours"))
    wanted = datetime.now(UTC) - timedelta(hours=float(lookback_hours))
    if since is None or wanted >= since:
        return
    created = since + timedelta(hours=float(job.config["lookback_hours"]))
    job_manager.merge_job_config(job.id, {"lookback_hours": (created - wanted).total_seconds() / 3600})
