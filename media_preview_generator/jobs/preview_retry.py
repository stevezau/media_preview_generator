"""A preview job's retry chain: which files a run leaves to retry, the retry job for them, and how the chain ends."""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from loguru import logger

from ..processing.retry_queue import scaled_backoff_delay
from ..results_versions.registry import HEAD_WARNING_KEY, REDO_MARKER
from ..shutdown import is_shutting_down
from ..web.job_models import Job, JobStatus, is_live_retry_chain
from ..web.jobs import JobManager
from .job_messages import (
    chain_leftover_warning,
    chapter_completion_warning,
    file_name_fields,
    gave_up_text,
    retry_job_label,
    retry_reason_text,
    server_wait_reason,
)
from .lifecycle import RetryStart, start_one_retry
from .orchestrator import SUCCESS_OUTCOME_KEYS, count_successes

if TYPE_CHECKING:
    from ..web.settings_manager import SettingsManager


class RetryNotStartedError(Exception):
    """A retry job was saved but its thread couldn't be started: the job is failed. The message is its error."""


@dataclass(frozen=True)
class Resolution:
    """How a run's webhook paths resolved against the servers.

    Attributes:
        unresolved_paths: Owned by no enabled server.
        failed_paths: Found and owned, but their processing failed. Their failed rows are already written with why,
            so they get no "not found" row or path-mapping hint, only a retry.
        node_failed: The same for files a node couldn't run, by path with the reason.
        outside_paths: Refused for where they are, so they get their row and never a retry.
        total_paths: How many paths the job sent.
        resolved_count: How many of them resolved.
        path_hints: Path-mapping hints for the job's log.
        path_hint_map: Path -> the hint that fits it.
        input_by_canonical: Canonical path -> the path the webhook sent.
    """

    unresolved_paths: list[str]
    failed_paths: list[str]
    node_failed: dict[str, str]
    outside_paths: list[str]
    total_paths: int
    resolved_count: int
    path_hints: list[str]
    path_hint_map: dict[str, str]
    input_by_canonical: dict[str, str]

    @classmethod
    def from_run(cls, resolution: dict) -> "Resolution":
        """Read ``RunResult.webhook_resolution``; a key the run didn't set is empty."""
        return cls(
            unresolved_paths=resolution.get("unresolved_paths") or [],
            failed_paths=resolution.get("failed_paths") or [],
            node_failed=resolution.get("node_failed") or {},
            outside_paths=resolution.get("outside_media_root") or [],
            total_paths=resolution.get("total_paths", 0),
            resolved_count=resolution.get("resolved_count", 0),
            path_hints=resolution.get("path_hints") or [],
            path_hint_map=resolution.get("path_hint_map") or {},
            input_by_canonical=resolution.get("input_by_canonical") or {},
        )


@dataclass(frozen=True)
class RetryBudget:
    """Where a job stands in its retries.

    Attributes:
        is_retry: Whether the job is itself a retry.
        attempt: Which retry it is; 0 for the first run.
        max_retries: How many retries the chain may make.
        delay_sec: The retry delay setting the backoff is scaled by.
    """

    is_retry: bool
    attempt: int
    max_retries: int
    delay_sec: int


@dataclass
class FileTally:
    """Each file's latest result across a retry chain.

    Attributes:
        not_found_on_disk: A server returned a path that doesn't exist.
        pending_registration_paths: Published, but a server hadn't indexed them yet (or waits for their chapters).
        owed_by_path: Per file with a result from any server, the servers that aren't finished with it.
        pending_by_server: Server name -> files waiting on it.
        chapter_waits_by_server: The part of ``pending_by_server`` waiting on chapters rather than on indexing.
        wait_reasons_by_server: Why each server's files wait, so the retry log can say it (#451).
        successes: Files that ended well.
        failed: Files that failed.
        partly_failed: Files that partly failed.
    """

    not_found_on_disk: list[str] = field(default_factory=list)
    pending_registration_paths: list[str] = field(default_factory=list)
    owed_by_path: dict[str, dict[str, str]] = field(default_factory=dict)
    pending_by_server: dict[str, int] = field(default_factory=dict)
    chapter_waits_by_server: dict[str, int] = field(default_factory=dict)
    wait_reasons_by_server: dict[str, dict[str, int]] = field(default_factory=dict)
    successes: int = 0
    failed: int = 0
    partly_failed: int = 0


@dataclass(frozen=True)
class RetryPlan:
    """The files a run leaves to retry.

    Attributes:
        paths: What a retry job would be sent.
        stale_inputs: The part of ``paths`` whose file wasn't found on disk.
    """

    paths: list[str]
    stale_inputs: list[str]


def results_job_id(job_config: dict, job_id: str) -> str:
    """The job whose Files panel gets this job's rows.

    A retry job's rows go to its chain's head, which is the row the user sees. Without this a retry that registers a
    previously pending file would leave the head's panel showing the stale ``pending_registration`` row forever.
    """
    return (job_config.get("parent_job_id") if job_config.get("is_retry") else None) or job_id


def _job_retry_budget(job_config: dict, settings: "SettingsManager") -> tuple[int, int]:
    """How many retries a preview job may make, and the base delay between them.

    Webhook and retry jobs carry both in their config. Scheduled, manual and Recently added jobs don't, and use the
    global retry policy, so a count of 0 in Settings turns retries off for every job.

    Args:
        job_config: The job's stored config.
        settings: The settings manager.

    Returns:
        ``(retry_count, retry_delay_seconds)``.
    """
    from ..processing.retry_queue import retry_policy

    def job_then_global(key: str, default: int) -> Any:
        own = job_config.get(key)
        return settings.get(key, default) if own is None else own

    # One policy reads both, so a job's own values get the same limits as the global ones.
    return retry_policy(SimpleNamespace(get=job_then_global))


def retry_budget(job_config: dict) -> RetryBudget:
    """Read a job's place in its retries from its config and the saved settings."""
    from ..web.settings_manager import get_settings_manager

    max_retries = int(job_config.get("max_retries", 0))
    retry_count, delay_sec = _job_retry_budget(job_config, get_settings_manager())
    return RetryBudget(
        is_retry=job_config.get("is_retry", False),
        attempt=int(job_config.get("retry_attempt", 0)),
        max_retries=max_retries or retry_count,
        delay_sec=delay_sec,
    )


def tally_file_results(file_results: list[dict]) -> FileTally:
    """Tally a chain's Files-panel rows, one per file.

    A retry's rows are written to its chain's head (``results_job_id``), so a retry must be given the head's rows:
    its own are empty, which would mark the chain completed with files still pending.

    The per-server pending counts feed log lines like "Retry 1/3: JellyTest needs another attempt × 4, next retry in
    120s", so the operator sees the actual blocker.

    Args:
        file_results: The rows.

    Returns:
        The tally.
    """
    # Chapters distinguish the attempt's outcome from retry eligibility. Older publisher rows
    # retain their status-based policy through the same helper used by the attempts API.
    from ..processing.retry_queue import CHAPTER_PUBLISHER_STATUSES, publisher_needs_retry

    tally = FileTally()
    for row in file_results:
        file_path = row.get("file")
        if not file_path:
            continue
        if row.get("outcome") == "partly_failed":
            tally.partly_failed += 1
        if servers := row.get("servers"):
            tally.owed_by_path[file_path] = {
                s["id"]: s["status"]
                for s in servers
                if s.get("id") and (publisher_needs_retry(s) or s.get("status") == "failed")
            }
        if row.get("outcome") in SUCCESS_OUTCOME_KEYS:
            tally.successes += 1
        elif row.get("outcome") == "failed":
            tally.failed += 1
        if row.get("outcome") == "skipped_file_not_found":
            tally.not_found_on_disk.append(file_path)
            continue
        pending_servers = [s for s in row.get("servers") or [] if publisher_needs_retry(s)]
        if not pending_servers:
            continue
        tally.pending_registration_paths.append(file_path)
        for server in pending_servers:
            name = server.get("name") or "?"
            tally.pending_by_server[name] = tally.pending_by_server.get(name, 0) + 1
            if server.get("status") in CHAPTER_PUBLISHER_STATUSES:
                tally.chapter_waits_by_server[name] = tally.chapter_waits_by_server.get(name, 0) + 1
            reasons = tally.wait_reasons_by_server.setdefault(name, {})
            why = server_wait_reason(server)
            reasons[why] = reasons.get(why, 0) + 1
    return tally


def plan_retry(resolution: Resolution, tally: FileTally, job_config: dict) -> RetryPlan:
    """Collect every path that needs a retry. They all go through one job, so a dispatch stays one row.

    Three kinds: paths no server knows (from resolution), files a server pointed at that aren't on disk, and files
    published before a server had indexed them.

    A not-found file is resubmitted as the webhook sent it, so it resolves again from scratch and keeps its item-id
    hint. One this job didn't dispatch has no webhook path and isn't resubmitted, so a retry reading the chain head's
    rows doesn't pick up a scan's own not-found files. ``webhook_paths`` is read from the job's config: a global
    setting of that name would be another job's paths.

    Args:
        resolution: How the run's paths resolved.
        tally: The chain's per-file results.
        job_config: The job's config.

    Returns:
        The plan.
    """
    input_by_canonical = resolution.input_by_canonical
    webhook_inputs = job_config.get("webhook_paths") or []
    stale_inputs: list[str] = []
    for not_found in tally.not_found_on_disk:
        sent = input_by_canonical.get(not_found) or (not_found if not_found in webhook_inputs else None)
        if sent and sent not in stale_inputs:
            stale_inputs.append(sent)
    paths = list(resolution.unresolved_paths)
    for sent in (*stale_inputs, *resolution.failed_paths, *resolution.node_failed):
        if sent not in paths:
            paths.append(sent)
    # Pending paths are the canonical paths a retry's items carry; the others are webhook inputs. A file
    # retried as its input already covers the servers it waits on, so it isn't listed a second time.
    paths.extend(
        [
            pending
            for pending in tally.pending_registration_paths
            if pending not in paths and input_by_canonical.get(pending, pending) not in paths
        ]
    )
    return RetryPlan(paths=paths, stale_inputs=stale_inputs)


def queue_retry(
    job_manager: JobManager,
    job_id: str,
    current_job: Job | None,
    budget: RetryBudget,
    resolution: Resolution,
    tally: FileTally,
    plan: RetryPlan,
    *,
    run_warning: str | None,
    start: Callable[[str, dict], None],
) -> str | None:
    """Queue the next retry of a run that left files behind, if it has a retry left, and say so in the job's log.

    Args:
        job_manager: The job manager.
        job_id: The job that just ran.
        current_job: Its row.
        budget: Where it stands in its retries.
        resolution: How its paths resolved.
        tally: The chain's per-file results.
        plan: What to retry; not empty.
        run_warning: The run's own warning.
        start: Starts the retry job with the keys merged into its config.

    Returns:
        The retry job's id, or None when no retry is left.

    Raises:
        RetryNotStartedError: The retry couldn't be started; ``end_unstarted_retry_chain`` then ends the chain.
    """
    # One source for both the WARNING log line and the retry job's persisted ``config["retry_reason"]``, so the two
    # can't drift, and the modal can show "Retried Nx because…" after the chain succeeds (when the live publishers
    # snapshot no longer says ``published_pending_registration``).
    retry_reason = {
        "unresolved": len(resolution.unresolved_paths),
        "stale_paths": len(plan.stale_inputs),
        "pending_by_server": dict(tally.pending_by_server),
        "chapter_waits_by_server": dict(tally.chapter_waits_by_server),
    }
    if tally.wait_reasons_by_server:
        retry_reason["wait_reasons_by_server"] = tally.wait_reasons_by_server
    if resolution.failed_paths:
        retry_reason["failed"] = len(resolution.failed_paths)
    if resolution.node_failed:
        retry_reason["node_failed"] = len(resolution.node_failed)

    if budget.is_retry:
        if budget.attempt >= budget.max_retries:
            return None
        next_attempt = budget.attempt + 1
    else:
        if budget.max_retries <= 0:
            return None
        next_attempt = 1
        # Kept before the retry can end: the chain's own error replaces this run's.
        if run_warning:
            job_manager.merge_job_config(job_id, {HEAD_WARNING_KEY: run_warning})

    retry_job_id = _spawn_retry_job(
        job_manager,
        job_id,
        current_job,
        budget,
        plan.paths,
        next_attempt,
        retry_reason=retry_reason,
        owed_by_path=tally.owed_by_path,
        input_by_canonical=resolution.input_by_canonical,
        start=start,
    )
    delay = scaled_backoff_delay(next_attempt, budget.delay_sec)
    reason = retry_reason_text(
        unresolved=len(resolution.unresolved_paths),
        failed=len(resolution.failed_paths),
        node_failed=resolution.node_failed,
        stale_paths=len(plan.stale_inputs),
        pending_by_server=tally.pending_by_server,
        wait_reasons_by_server=tally.wait_reasons_by_server,
    )
    # WARNING (not INFO): something on this run didn't resolve.
    if budget.is_retry:
        job_manager.add_log(
            job_id,
            f"WARNING - Retry {budget.attempt}/{budget.max_retries}: {reason}, next retry in {delay}s",
        )
    else:
        job_manager.add_log(
            job_id,
            f"WARNING - {reason}, retry scheduled in {delay}s (retry 1 of {budget.max_retries})",
        )
    return retry_job_id


def _spawn_retry_job(
    job_manager: JobManager,
    job_id: str,
    current_job: Job | None,
    budget: RetryBudget,
    paths: list[str],
    attempt: int,
    *,
    retry_reason: dict,
    owed_by_path: dict[str, dict[str, str]],
    input_by_canonical: dict[str, str],
    start: Callable[[str, dict], None],
) -> str:
    """Create and start the retry job for ``paths``, and put its chain's head into the scheduled state.

    The job is saved with everything it runs with, so Resume or a restart runs it on the same files and servers even
    when its thread never got that far.

    ``retry_reason`` is persisted on the retry's config so the modal's "Retried Nx because…" banner survives chain
    success: the live ``publishers`` snapshot gets refreshed by ``merge_chain_publishers_best_per_path`` once the
    chain succeeds, and no longer shows what was pending.

    Returns:
        The retry job's id; an already live one for this attempt is returned and left alone.

    Raises:
        RetryNotStartedError: The job was saved but couldn't be started, and is failed.
    """
    job_config = (current_job.config or {}) if current_job else {}
    parent_id = job_config.get("parent_job_id") or job_id
    name_fields = file_name_fields(paths)
    parent_library = _retry_parent_title(current_job, paths, name_fields["webhook_basenames"])
    # The slow backoff schedule, scaled by the retry delay setting: a server that hasn't scanned a
    # file yet often takes minutes, so attempts must not be seconds apart.
    backoff_delay = scaled_backoff_delay(attempt, budget.delay_sec)
    scheduled_at = (datetime.now(UTC) + timedelta(seconds=backoff_delay)).isoformat()
    # The originating server triple keeps the retry's row under the source pill of whichever server fired the
    # webhook. The publish pin is ``config.server_id``, handled in ``_retry_overrides``.
    server_id = current_job.server_id if current_job else None
    server_name = current_job.server_name if current_job else None
    server_type = current_job.server_type if current_job else None
    child_config = {
        "is_retry": True,
        "parent_job_id": parent_id,
        "retry_attempt": attempt,
        "max_retries": budget.max_retries,
        "retry_delay": backoff_delay,
        "scheduled_at": scheduled_at,
        **name_fields,
        "retry_reason": retry_reason,
    }
    # A retry of a results versions redo belongs to it: the chain's last job marks it done.
    if job_config.get(REDO_MARKER):
        child_config[REDO_MARKER] = job_config[REDO_MARKER]
    overrides = _retry_overrides(job_config, budget, paths, owed_by_path, input_by_canonical)

    def create() -> Job:
        return job_manager.create_job(
            library_name=retry_job_label(parent_library, paths),
            config={**child_config, **overrides},
            priority=current_job.priority if current_job else 2,
            server_id=server_id,
            server_name=server_name,
            server_type=server_type,
        )

    def mark_scheduled_and_start(retry_id: str) -> None:
        # Marked before the start: a retry that runs at once must find the head already waiting for it.
        _mark_chain_scheduled(
            job_manager,
            job_id,
            current_job,
            budget,
            parent_id=parent_id,
            attempt=attempt,
            basename=parent_library,
            scheduled_at=scheduled_at,
            wait_seconds=backoff_delay,
        )
        head = job_manager.get_job(parent_id)
        if head is None or head.status is JobStatus.CANCELLED:
            # Cancelled before it was a chain, so the cancel didn't reach this retry.
            job_manager.cancel_job(retry_id)
            return
        start(retry_id, overrides)

    retry_job, started = start_one_retry(job_manager, parent_id, attempt, create=create, start=mark_scheduled_and_start)
    if started is RetryStart.NOT_STARTED:
        failed = job_manager.get_job(retry_job.id)
        raise RetryNotStartedError(str(failed.error if failed else "The retry job was deleted before it started"))
    return retry_job.id


def _mark_chain_scheduled(
    job_manager: JobManager,
    job_id: str,
    current_job: Job | None,
    budget: RetryBudget,
    *,
    parent_id: str,
    attempt: int,
    basename: str,
    scheduled_at: str,
    wait_seconds: int,
) -> None:
    """Put the chain's head into the scheduled state. Never raises."""
    server_id = current_job.server_id if current_job else None
    server_name = current_job.server_name if current_job else None
    server_type = current_job.server_type if current_job else None
    # Put the head into chain mode so the user-visible row shows the "Retry N/M" chip and countdown. The retry job
    # itself is hidden by /api/jobs's is_retry filter. The states:
    #   scheduled -> head PENDING + retry_eta
    #   running   -> head RUNNING (``mark_retry_chain_running``, when the retry has its slot)
    #   completed -> head COMPLETED (``end_retry_chain``, when nothing is left)
    #   exhausted -> head FAILED, or COMPLETED with a warning when any file of the chain succeeded
    #
    # ``source`` comes from the head, not ``current_job``: that may itself be a retry, without the trigger label.
    head = job_manager.get_job(parent_id) if parent_id != job_id else current_job
    try:
        job_manager.upsert_retry_chain_job(
            basename=basename,
            attempt=attempt,
            max_attempts=budget.max_retries,
            next_run_at=scheduled_at,
            wait_seconds=wait_seconds,
            outcome="scheduled",
            originating_job_id=parent_id,
            server_id=server_id,
            server_name=server_name,
            server_type=server_type,
            source=(head.config or {}).get("source") if head else None,
        )
    except Exception as exc:
        # Best-effort: the retry still runs, the head's chip just won't tick down. WARNING so a
        # silently broken chip shows in normal logs.
        logger.warning(
            "upsert_retry_chain_job(scheduled) failed for parent {}: {}: {}",
            parent_id,
            type(exc).__name__,
            exc,
        )


def _retry_parent_title(current_job: Job | None, paths: list[str], basenames: list[str]) -> str:
    """What a retry is named after: its parent's title, without an earlier "Retry: " so it never stacks, else its
    file names."""
    title = (current_job.library_name or "") if current_job else ""
    if title.startswith("Retry: "):
        title = title[len("Retry: ") :]
    if title:
        return title
    return basenames[0] if len(paths) == 1 else f"{len(paths)} files"


def _retry_overrides(
    job_config: dict,
    budget: RetryBudget,
    paths: list[str],
    owed_by_path: dict[str, dict[str, str]],
    input_by_canonical: dict[str, str],
) -> dict:
    """What a retry job runs with on top of its own config, taken from the job it retries."""
    overrides = {
        "sort_by": "newest",
        "webhook_paths": paths,
        "webhook_retry_count": budget.max_retries,
        "webhook_retry_delay": budget.delay_sec,
    }
    if job_config.get("source"):
        overrides["source"] = job_config["source"]
    # What the job asked for: a Regenerate job's retry regenerates too (bar what it already
    # regenerated), and an upgrade's retry still removes the replaced release's previews.
    for key in ("force_generate", "regenerate_thumbnails", "webhook_deleted_paths", "redo_older"):
        if job_config.get(key):
            overrides[key] = job_config[key]
    # A sent path can stand for several files (each server's folder for it): each is listed here.
    owed = {
        path: servers
        for path, servers in owed_by_path.items()
        if path in paths or input_by_canonical.get(path, path) in paths
    }
    if owed:
        overrides["retry_owed"] = owed
    # Only an EXPLICIT publish pin (manual reprocess, multi-Plex pinned jobs) is inherited. The job's own
    # ``server_id`` says WHICH SERVER FIRED the webhook; ``config.server_id`` says WHICH SERVER TO PUBLISH TO. Plex
    # ``media.added`` webhooks set the first and leave the second unset so the dispatch fans out, and the retry must
    # match, or pending registrations on Jellyfin/Emby are never retried while Plex is re-run for nothing.
    if job_config.get("server_id"):
        overrides["server_id"] = job_config["server_id"]
    # A multi-server pick has no single pin; the retry keeps the picked servers as its allow-list
    # so a file shared with an unpicked server isn't published there.
    if job_config.get("libraries"):
        overrides["libraries"] = job_config["libraries"]
    # The vendor webhook's hints keep the retry on the orchestrator's hint short-circuit (no slow Plex resolution);
    # without them a retry of a Jellyfin-only webhook fails in plex_server() because Plex isn't configured.
    hints = job_config.get("webhook_item_id_hints")
    if hints:
        retained = {p: hints[p] for p in paths if p in hints}
        if retained:
            overrides["webhook_item_id_hints"] = retained
    return overrides


def end_unstarted_retry_chain(job_manager: JobManager, job_id: str, budget: RetryBudget, reason: str) -> None:
    """End a run whose retry couldn't be started, and its chain's head with it.

    Args:
        job_manager: The job manager.
        job_id: The job that just ran.
        budget: Where it stands in its retries.
        reason: The error of the retry that didn't start.
    """
    message = f"A retry of this job failed: {reason}"
    job_manager.add_log(job_id, f"ERROR - {message}")
    if budget.is_retry:
        # The head words it from this job's error.
        job_manager.complete_job(job_id, error=reason)
        settle_ended_retry_chain(job_manager, job_id)
        return
    head = job_manager.get_job(job_id)
    if head is None:
        return
    # Ends the run's own bookkeeping: left counted as running, the job can't be deleted until a restart.
    job_manager.complete_job(job_id, error=message)
    job_manager.upsert_retry_chain_job(
        basename=head.library_name or "",
        attempt=1,
        max_attempts=budget.max_retries,
        next_run_at=None,
        wait_seconds=None,
        outcome="exhausted",
        originating_job_id=job_id,
        reason=message,
        successes=count_successes(head.progress.outcome),
    )


def end_retry_chain(
    job_manager: JobManager, job_config: dict, budget: RetryBudget, plan: RetryPlan, tally: FileTally
) -> None:
    """Finish a chain's head after a retry that queued no further retry.

    With nothing left to retry the chain is completed, with a warning for files no retry covered. With files left and
    no retry, it is exhausted. The head shows either as FAILED when it has something to report and none of the chain's
    files succeeded, else as COMPLETED.

    Args:
        job_manager: The job manager.
        job_config: The retry job's config.
        budget: Where it stands in its retries.
        plan: What it left to retry.
        tally: The chain's per-file results.
    """
    head_id = job_config.get("parent_job_id")
    if not head_id:
        return
    head = job_manager.get_job(head_id)
    if head is None:
        return
    reason: str | None
    if plan.paths:
        outcome = "exhausted"
        reason = f"{gave_up_text(len(plan.paths), budget.max_retries)} Check the Files panel for the affected paths."
    else:
        outcome = "completed"
        # Rows stop at the per-outcome cap; the head's own tally doesn't. A file past the
        # cap has no row, so no retry ran it: it is still as the head's run left it.
        head_tally = head.progress.outcome or {}
        row_cap = job_manager._FILE_RESULTS_PER_OUTCOME_CAP
        reason = chain_leftover_warning(
            len(tally.not_found_on_disk) + max(0, head_tally.get("skipped_file_not_found", 0) - row_cap),
            tally.failed + max(0, head_tally.get("failed", 0) - row_cap),
            tally.partly_failed + max(0, head_tally.get("partly_failed", 0) - row_cap),
        )

    publishers, chapter_rows_truncated = _chain_publishers(job_manager, head_id)
    chapter_warning = chapter_completion_warning(
        publishers, include_pending=not bool(plan.paths), truncated=chapter_rows_truncated
    )
    if chapter_warning:
        reason = " ".join(part for part in (reason, chapter_warning) if part)

    try:
        job_manager.upsert_retry_chain_job(
            basename=(head.library_name or ""),
            attempt=budget.attempt,
            max_attempts=budget.max_retries,
            next_run_at=None,
            wait_seconds=None,
            outcome=outcome,
            originating_job_id=head_id,
            reason=reason,
            source=(head.config or {}).get("source"),
            publishers=publishers,
            successes=max(tally.successes, count_successes(head.progress.outcome)),
        )
    except Exception as exc:
        # WARNING (not DEBUG): a terminal-state upsert failure leaves the head stuck PENDING/RUNNING
        # forever even though no further retries will fire.
        logger.warning(
            "upsert_retry_chain_job({}) failed for parent {}: {}: {}",
            outcome,
            head_id,
            type(exc).__name__,
            exc,
        )


def _chain_publishers(job_manager: JobManager, head_id: str) -> tuple[list[dict] | None, bool]:
    """The chain head's publisher rows from every attempt, and whether some chapter rows were cut off.

    The BEST status per (server, path) is kept, so a retry's "already existed" doesn't replace the "published" of the
    attempt that made the preview.
    """
    publishers = None
    truncated = False
    try:
        from .orchestrator import merge_chain_publishers_best_per_path

        file_results = list(job_manager.get_file_results(head_id, dedup_by_path=False))
        truncated = any(row.get("outcome") == "truncated:chapter_incomplete" for row in file_results)
        publishers = merge_chain_publishers_best_per_path(file_results) or None
    except Exception as exc:
        logger.debug(
            "Could not aggregate publishers for chain {}: {}: {}",
            head_id,
            type(exc).__name__,
            exc,
        )
    return publishers, truncated


def another_retry_is_live(job_manager: JobManager, head_id: str, job_id: str) -> bool:
    """Whether a retry of the chain other than ``job_id`` is still pending or running."""
    return any(
        other.id != job_id
        and (other.config or {}).get("parent_job_id") == head_id
        and other.status in (JobStatus.PENDING, JobStatus.RUNNING)
        for other in job_manager.get_all_jobs()
    )


def settle_ended_retry_chain(job_manager: JobManager, job_id: str) -> None:
    """Finish a retry chain's head row when its retry job failed outright, or cancel it with a cancelled retry.

    The head is normally settled from the retry's results. A retry that ends on an error or is cancelled has none,
    and the head would otherwise wait for an attempt that never comes, which also makes its schedule skip every
    later tick.

    Args:
        job_manager: The job manager.
        job_id: The job a runner has just finished with. Anything but a failed or cancelled retry of a live chain
            is left alone.
    """
    child = job_manager.get_job(job_id)
    if child is None or child.status not in (JobStatus.FAILED, JobStatus.CANCELLED) or is_shutting_down():
        return
    cfg = child.config or {}
    head = job_manager.get_job(cfg.get("parent_job_id") or "") if cfg.get("is_retry") else None
    if head is None or not is_live_retry_chain(head.config):
        return
    if another_retry_is_live(job_manager, head.id, job_id):
        return
    if child.status == JobStatus.CANCELLED:
        job_manager.cancel_job(head.id)
        return
    job_manager.upsert_retry_chain_job(
        basename=head.library_name or "",
        attempt=int(cfg.get("retry_attempt", 0)),
        max_attempts=int(cfg.get("max_retries", 0)),
        next_run_at=None,
        wait_seconds=None,
        outcome="exhausted",
        originating_job_id=head.id,
        reason=f"A retry of this job failed: {child.error}",
        successes=count_successes(head.progress.outcome),
    )
