"""The sentences a job shows and logs: file names, completion messages, retry reasons."""

import os
import re

from ..web.job_models import Job
from .orchestrator import count_successes

# How many file names a job stores for the UI to list; ``path_count`` keeps the real total.
FILE_NAMES_SHOWN = 20


def file_name_fields(paths: list[str]) -> dict:
    """The job config keys the UI reads to show which files a job runs.

    Args:
        paths: The files the job runs.

    Returns:
        ``webhook_basenames`` (the first few names) and ``path_count``.
    """
    return {"webhook_basenames": [os.path.basename(p) for p in paths[:FILE_NAMES_SHOWN]], "path_count": len(paths)}


def derived_file_name_fields(config: dict) -> dict:
    """:func:`file_name_fields` for a job with webhook paths but no names yet, keeping a ``path_count`` it has."""
    paths = config.get("webhook_paths")
    if not paths or config.get("webhook_basenames"):
        return {}
    fields = file_name_fields(paths)
    if config.get("path_count"):
        del fields["path_count"]
    return fields


def _not_found_message(not_found: int, total: int, *, nothing_succeeded: bool, retry_scheduled: bool) -> str:
    """What a finished job says about files that weren't on disk.

    Path mappings are only blamed when nothing succeeded: a scan that found 115,831 previews in place and 6 files
    missing has working mappings.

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


def server_wait_reason(server_row: dict) -> str:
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


def retry_reason_text(
    *,
    unresolved: int,
    failed: int,
    node_failed: dict[str, str],
    stale_paths: int,
    pending_by_server: dict[str, int],
    wait_reasons_by_server: dict[str, dict[str, int]],
) -> str:
    """Why a run queues a retry, as its job log line says it.

    Args:
        unresolved: Webhook files no server has.
        failed: Files whose processing failed.
        node_failed: Path -> why its node couldn't run it.
        stale_paths: Files that weren't on disk.
        pending_by_server: Server name -> files that need another attempt there.
        wait_reasons_by_server: Server name -> reason -> files.
    """
    parts = []
    if unresolved:
        parts.append(f"{unresolved} not found on any server")
    if failed:
        parts.append(f"{failed} failed")
    parts.extend(_node_failure_clauses(node_failed))
    if stale_paths:
        parts.append(f"{stale_paths} stale path(s)")
    if pending_by_server:
        parts.append(_pending_server_clauses(pending_by_server, wait_reasons_by_server))
    return ", ".join(parts) or "issues"


def retry_wait_reasons(retry_config: dict | None) -> str:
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


def file_problem_clauses(failure_count: int, outcome: dict | None, *, retry_scheduled: bool) -> list[str]:
    """What a finished job says about files that failed or weren't on disk, each count once.

    Args:
        failure_count: FFmpeg failures recorded for the job. Only used when the tally counts no failed file.
        outcome: The job's per-file outcome tally.
        retry_scheduled: This job queued a retry for stale paths.

    Returns:
        The clauses, in the order they're read: failed, partly failed, not found, how many were fine.
    """
    outcome = outcome or {}
    not_found = outcome.get("skipped_file_not_found", 0)
    failed = outcome.get("failed", 0)
    partly = outcome.get("partly_failed", 0)
    total = sum(outcome.values())
    nothing_succeeded = count_successes(outcome) == 0
    # A file still waiting on its server isn't a failure of this run.
    fine = count_successes(outcome) - partly + outcome.get("skipped_not_indexed", 0)
    # With files not found and nothing made, the not-found clause already says the run made nothing.
    tally_failed = failed > 0 and not (not_found > 0 and nothing_succeeded)

    clauses = []
    if tally_failed and fine == 0 and not partly:
        clauses.append(
            f"{failed} of {total} item(s) failed; no previews were generated. Check the per-item logs above."
        )
    elif tally_failed:
        clauses.append(f"{failed:,} file(s) failed")
    elif failure_count and not partly:
        clauses.append(f"{failure_count:,} file(s) failed")
    if partly:
        clauses.append(f"{partly:,} file(s) partly failed")
    if not_found > 0:
        clauses.append(
            _not_found_message(not_found, total, nothing_succeeded=nothing_succeeded, retry_scheduled=retry_scheduled)
        )
    if tally_failed and fine > 0:
        clauses.append(f"{fine:,} of {total:,} file(s) were fine")
    return clauses


def chapter_completion_warning(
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


def retry_job_label(parent_name: str, paths: list[str]) -> str:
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


def classify_job_completion(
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

    One FFmpeg failure among many successes is a partial failure: red needs nothing in the success columns.
    """
    outcome = outcome or {}
    success_total = count_successes(outcome)
    has_any_failure = bool(failures) or outcome.get("failed", 0) + outcome.get("partly_failed", 0) > 0
    all_not_found = success_total == 0 and outcome.get("skipped_file_not_found", 0) > 0 and not spawned_retry_id
    all_items_failed = has_any_failure and success_total == 0
    nothing_resolved = total_paths > 0 and resolved_count == 0 and not spawned_retry_id
    retry_exhausted = is_retry and bool(retry_paths) and not spawned_retry_id

    # Like every other gate here, an exhausted chain is red only when nothing succeeded.
    if all_items_failed or all_not_found or nothing_resolved or (retry_exhausted and success_total == 0):
        return "error"
    return "warning"


def retry_completion_message(
    *,
    retry_paths: list,
    spawned_retry_id: str | None,
    pending_by_server: dict,
    effective_max: int,
    wait_reasons_by_server: dict | None = None,
) -> tuple[str, str]:
    """Decide what the per-job log line should say when a retry job finishes.

    A chain that ran out of attempts must not end on a success line.

    Returns:
        ``("INFO", "Retry job completed successfully")`` when the chain succeeded.
        ``("WARNING", "N file(s) still need attention … after M retries, …")`` when
        ``retry_paths`` is non-empty AND ``spawned_retry_id`` is ``None``
        (chain ran out of attempts).
    """
    if retry_paths and not spawned_retry_id:
        pending_summary = (
            _pending_server_clauses(pending_by_server, wait_reasons_by_server or {})
            or f"{len(retry_paths)} path(s) still incomplete"
        )
        return "WARNING", f"{gave_up_text(len(retry_paths), effective_max)} ({pending_summary})"
    return "INFO", "Retry job completed successfully"


def _retries_text(count: int) -> str:
    return f"{count} {'retry' if count == 1 else 'retries'}"


def gave_up_text(file_count: int, retries: int) -> str:
    """The final give-up of a retry chain, as the job log and the chain head's row say it."""
    return (
        f"{file_count} file(s) still need attention after {_retries_text(retries)}, so no more "
        "retries are queued. The next scheduled scan will pick them up."
    )


def chain_leftover_warning(not_found: int, failed: int, partly: int = 0) -> str | None:
    """What a retry chain that finished still warns about on its head's row.

    A chain re-runs the files waiting on a server and a webhook's missing files. A scan's files that failed or
    weren't on disk get no retry, so the chain finishing must not wipe them to a green "Completed".

    Args:
        not_found: Files whose latest result is still ``skipped_file_not_found``.
        failed: Files whose latest result is still ``failed``.
        partly: Files whose latest result is still ``partly_failed``.

    Returns:
        The warning, or None when every file finished.
    """
    parts = []
    if failed:
        parts.append(f"{failed:,} file(s) failed")
    if partly:
        parts.append(f"{partly:,} file(s) partly failed")
    if not_found:
        parts.append(_not_found_message(not_found, not_found, nothing_succeeded=False, retry_scheduled=False))
    return join_error_clauses(parts) or None


def not_indexed_message(count: int, *, is_retry: bool, retry_attempt: int, effective_max: int) -> str:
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
        return gave_up_text(count, retry_attempt)
    if effective_max <= 0:
        return (
            f"{count} file(s) weren't indexed by the media server yet, and retries are off (Settings → Processing options → Retry policy). "
            "The next scheduled scan will pick them up."
        )
    return (
        f"{count} file(s) weren't indexed by the media server yet, and no retry was queued for them. "
        "The next scheduled scan will pick them up."
    )


def format_retry_wait_server_label(parent_job: Job | None, run_job_config: Job | None) -> str:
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
       they don't match the pin would name the source as the target.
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


def format_eta(seconds: float) -> str:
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


def join_error_clauses(parts: list[str]) -> str:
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
