"""What happens after a preview run: rows for what wasn't found, the retry chain, and how the job ends."""

from collections.abc import Callable

from ..shutdown import is_shutting_down
from ..web.job_models import Job
from ..web.jobs import JobManager
from .job_messages import (
    chapter_completion_warning,
    classify_job_completion,
    file_problem_clauses,
    join_error_clauses,
    not_indexed_message,
    retry_completion_message,
)
from .preview_retry import (
    FileTally,
    Resolution,
    RetryBudget,
    RetryNotStartedError,
    RetryPlan,
    end_retry_chain,
    end_unstarted_retry_chain,
    plan_retry,
    queue_retry,
    results_job_id,
    retry_budget,
    tally_file_results,
)
from .preview_run import PreviewRun
from .run_result import RunResult


def finish_preview_run(
    job_manager: JobManager, job_id: str, run: PreviewRun, *, start_retry: Callable[[str, dict], None]
) -> None:
    """Record a run's outcome, queue a retry for what it left, and end the job.

    A job stopped by a shutdown isn't ended, so the next start revives it.

    Args:
        job_manager: The job manager.
        job_id: The job.
        run: What its run left behind.
        start_retry: Starts a retry job with the keys merged into its config.
    """
    result = run.result
    if result.error:
        # The run could not go ahead. The orchestrator has logged why, and its warning is the sentence
        # for the user.
        job_manager.complete_job(job_id, error=result.warning or result.error)
        return
    if result.outcome:
        job_manager.set_job_outcome(job_id, result.outcome)

    current_job = job_manager.get_job(job_id)
    if current_job is None:
        # Deleted while it ran. Without its config a retry would have none of its limits.
        return
    status = getattr(current_job.status, "value", current_job.status)
    job_config = current_job.config or {}
    resolution = Resolution.from_run(result.webhook_resolution)
    for hint in resolution.path_hints:
        job_manager.add_log(job_id, f"INFO - {hint}")
    _record_unresolved_rows(job_manager, job_id, job_config, resolution, uncapped=run.results_job_id != job_id)

    budget = retry_budget(job_config)
    # Read after the rows above are written, and from the chain head for a retry.
    tally = tally_file_results(job_manager.get_file_results(results_job_id(job_config, job_id), dedup_by_path=True))
    plan = plan_retry(resolution, tally, job_config)

    retry_job_id = None
    # A stop kills this run's files, so no retry is queued from it and the job isn't finished:
    # it stays RUNNING and the next start revives it, whether or not it has an error to report.
    if plan.paths and status != "cancelled":
        if is_shutting_down():
            job_manager.leave_for_revive(job_id)
            return
        try:
            retry_job_id = queue_retry(
                job_manager,
                job_id,
                current_job,
                budget,
                resolution,
                tally,
                plan,
                run_warning=result.warning,
                start=start_retry,
            )
        except RetryNotStartedError as exc:
            _log_failures(job_manager, job_id, run.failures)
            end_unstarted_retry_chain(job_manager, job_id, budget, str(exc))
            return

    # Cancelled while the retry was being made.
    cancelled_since = retry_job_id is not None and job_manager.is_cancellation_requested(job_id)
    if cancelled_since:
        status = "cancelled"

    if budget.is_retry and not retry_job_id and status != "cancelled":
        end_retry_chain(job_manager, job_id, job_config, budget, plan, tally)

    if status == "cancelled":
        job_manager.add_log(job_id, "WARNING - Job cancelled by user")
        job_manager.cancel_job(job_id)
        return
    _complete_preview_job(job_manager, job_id, current_job, run, resolution, budget, tally, plan, retry_job_id)


def _record_unresolved_rows(
    job_manager: JobManager, job_id: str, job_config: dict, resolution: Resolution, *, uncapped: bool
) -> None:
    """Give each path that reached no server its Files-panel row. ``unresolved_paths`` is owned by no enabled
    server."""
    generic_detail = (
        "file may not be scanned yet, or the server's path mappings (Edit server, Path mappings tab) may need adjusting"
    )
    target = results_job_id(job_config, job_id)
    for path in (*resolution.unresolved_paths, *resolution.outside_paths):
        # This path's own hint: paths in one webhook can have different mismatches.
        detail = resolution.path_hint_map.get(path) or generic_detail
        job_manager.record_file_result(
            target,
            path,
            "unresolved_vendor",
            f"Not found on any configured media server: {detail}",
            uncapped=uncapped,
        )


def _complete_preview_job(
    job_manager: JobManager,
    job_id: str,
    current_job: Job | None,
    run: PreviewRun,
    resolution: Resolution,
    budget: RetryBudget,
    tally: FileTally,
    plan: RetryPlan,
    retry_job_id: str | None,
) -> None:
    """End the job: with an error or warning naming every problem, or as a success."""
    error_parts = _problem_clauses(job_manager, job_id, current_job, run, resolution, budget, plan, retry_job_id)
    if retry_job_id:
        # Only this key: replacing the config from the snapshot read earlier could put back a key
        # another thread changed since.
        job_manager.merge_job_config(
            job_id,
            {
                "resolution_summary": {
                    "total": resolution.total_paths,
                    "resolved": resolution.resolved_count,
                    "unresolved": len(resolution.unresolved_paths),
                    "not_found_on_disk": len(tally.not_found_on_disk),
                    "retry_job_ids": [retry_job_id],
                }
            },
        )
    elif resolution.unresolved_paths:
        if budget.is_retry:
            error_parts.append(f"Could not find on any server after {budget.max_retries} attempt(s)")
        else:
            error_parts.append(f"{len(resolution.unresolved_paths)} item(s) not found on any server")

    # A server a scan couldn't list is worth saying whatever else the job reports.
    if error_parts and run.result.warning:
        error_parts.append(run.result.warning)

    if not error_parts:
        _complete_without_problems(job_manager, job_id, run.result, budget, tally, plan, retry_job_id)
        return
    if resolution.total_paths > 0 and resolution.resolved_count < resolution.total_paths:
        message = f"{resolution.resolved_count}/{resolution.total_paths} processed; " + join_error_clauses(error_parts)
    else:
        message = join_error_clauses(error_parts)
    job_manager.add_log(job_id, f"WARNING - {message}")
    classification = classify_job_completion(
        failures=run.failures,
        outcome=run.result.outcome,
        is_retry=budget.is_retry,
        retry_paths=plan.paths,
        spawned_retry_id=retry_job_id,
        total_paths=resolution.total_paths,
        resolved_count=resolution.resolved_count,
    )
    if classification == "error":
        job_manager.complete_job(job_id, error=message)
    else:
        job_manager.complete_job(job_id, warning=message)


def _problem_clauses(
    job_manager: JobManager,
    job_id: str,
    current_job: Job | None,
    run: PreviewRun,
    resolution: Resolution,
    budget: RetryBudget,
    plan: RetryPlan,
    retry_job_id: str | None,
) -> list[str]:
    """The problems to name in the job's message; each failed file also gets its own log line here."""
    failures = run.failures
    _log_failures(job_manager, job_id, failures)

    # Not logged clause by clause: the joined summary is the job log's one line for them.
    parts = file_problem_clauses(
        len(failures), run.result.outcome, retry_scheduled=bool(retry_job_id and plan.stale_inputs)
    )
    if resolution.outside_paths:
        parts.append(f"{len(resolution.outside_paths)} path(s) outside the media folder")
    chapter_warning = chapter_completion_warning(
        current_job.publishers if current_job else None,
        include_pending=not bool(retry_job_id),
    )
    if chapter_warning:
        parts.append(chapter_warning)
    if retry_job_id:
        parts.append(f"{len(plan.paths)} path(s) sent for retry")
    return parts


def _log_failures(job_manager: JobManager, job_id: str, failures: list) -> None:
    """A log line for each file that failed."""
    if not failures:
        return
    job_manager.add_log(job_id, f"WARNING - {len(failures)} file(s) failed during processing")
    for i, failure in enumerate(failures, 1):
        worker = f"[{failure['worker_type']}] " if failure.get("worker_type") else ""
        job_manager.add_log(
            job_id,
            f"ERROR - {i}. {worker}exit={failure['exit_code']} | {failure['reason']} | {failure['file']}",
        )


def _complete_without_problems(
    job_manager: JobManager,
    job_id: str,
    result: RunResult,
    budget: RetryBudget,
    tally: FileTally,
    plan: RetryPlan,
    retry_job_id: str | None,
) -> None:
    """End a job with nothing to report: as completed, or with the one warning that still applies."""
    enumeration_warning = result.warning
    # Files that ended in skipped_not_indexed get an amber badge, not a green "Completed". A job that queued a
    # retry never gets here (its message names the retry), so these files get no retry from this job: say so
    # instead of promising one.
    not_indexed_count = result.outcome.get("skipped_not_indexed", 0)
    if not_indexed_count > 0:
        message = not_indexed_message(
            not_indexed_count,
            is_retry=budget.is_retry,
            retry_attempt=budget.attempt,
            effective_max=budget.max_retries,
        )
        if enumeration_warning:
            message = join_error_clauses([message, enumeration_warning])
        job_manager.add_log(job_id, f"WARNING - {message}")
        job_manager.complete_job(job_id, warning=message)
    elif budget.is_retry:
        level, message = retry_completion_message(
            retry_paths=plan.paths,
            spawned_retry_id=retry_job_id,
            pending_by_server=tally.pending_by_server,
            effective_max=budget.max_retries,
            wait_reasons_by_server=tally.wait_reasons_by_server,
        )
        job_manager.add_log(job_id, f"{level} - {message}")
        if level == "WARNING":
            job_manager.complete_job(job_id, warning=message)
        else:
            job_manager.complete_job(job_id)
    elif enumeration_warning:
        # Set when a multi-server full scan couldn't list a library (e.g. Jellyfin /Items timed out): without it
        # that ended as a plain green "completed" with nothing processed.
        job_manager.add_log(job_id, f"WARNING - {enumeration_warning}")
        job_manager.complete_job(job_id, warning=enumeration_warning)
    else:
        job_manager.add_log(job_id, "INFO - Job completed successfully")
        job_manager.complete_job(job_id)
