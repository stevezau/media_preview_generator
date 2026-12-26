"""One preview run of a job that holds its start-up slot: load its config, mark it running, process its files."""

from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from loguru import logger

from ..job_kinds import JOB_KIND_PREVIEWS
from ..web.job_models import Job
from ..web.jobs import JobManager
from .group_runtime import build_selected_gpus, fit_pool_to_settings
from .lifecycle import job_freeze_check, worker_cards
from .preview_config import LibrarySelectionError, apply_job_config, fail_invalid_config, working_folder
from .preview_wait import mark_retry_chain_running
from .run_result import RunResult

if TYPE_CHECKING:
    from ..config import Config


@dataclass(frozen=True)
class PreviewRun:
    """What one run of a preview job left behind for its outcome.

    Attributes:
        result: What the orchestrator returned.
        earlier_failures: The failures a parked run had recorded before it was parked.
        failures: ``earlier_failures`` and this run's.
        results_job_id: The job whose Files panel got this run's rows: a retry chain's head, else the job itself.
    """

    result: RunResult
    failures: list[dict]
    results_job_id: str


def _log_item_complete(display_name: str, title: str, success: bool) -> None:
    """Log one finished file of a preview job.

    The checking stage finishes every already-done file of a scan (4 INFO lines per such file were 92% of a 12 h log),
    so its successes are DEBUG: the job's "Processing complete: …" line counts them.

    Args:
        display_name: The worker that finished it, or the checking stage's ``CHECK_STAGE_WORKER_NAME``.
        title: The file's title.
        success: Whether it succeeded.
    """
    from .job_tracker import CHECK_STAGE_WORKER_NAME

    level = "DEBUG" if success and display_name == CHECK_STAGE_WORKER_NAME else "INFO"
    logger.log(level, "{} completed: {!r} ({})", display_name, title, "success" if success else "failed")


def load_job_config(job_manager: JobManager, job_id: str, job: Job, config_overrides: dict | None) -> "Config | None":
    """Build the config the job runs with from the saved settings and the job's own.

    Args:
        job_manager: The job manager.
        job_id: The job.
        job: Its row, used when it can no longer be read.
        config_overrides: The keys this start merged into the job.

    Returns:
        The config, or None when the job was failed because it can't run.
    """
    from ..config import ConfigValidationError, load_config
    from ..web.settings_manager import get_settings_manager

    try:
        config = load_config(server_id=(config_overrides or {}).get("server_id") or None)
        apply_job_config(config, job_manager.get_job(job_id) or job, config_overrides, get_settings_manager())
    except ConfigValidationError as exc:
        fail_invalid_config(job_manager, job_id, exc)
        return None
    except LibrarySelectionError as exc:
        job_manager.add_log(job_id, f"ERROR - {exc}")
        job_manager.complete_job(job_id, error=str(exc))
        return None
    return config


def use_working_folder(config: "Config", job_scope: ExitStack) -> None:
    """Give the run its own temp folder for as long as ``job_scope`` is open.

    Raises:
        RuntimeError: The folder can't be written to.
    """
    from ..processing.ffmpeg_output import verify_tmp_folder_health

    config.working_tmp_folder = job_scope.enter_context(working_folder(config.tmp_folder))
    tmp_ok, tmp_messages = verify_tmp_folder_health(config.working_tmp_folder)
    for message in tmp_messages:
        logger.warning(
            "Working temp folder health check on {}: {}. Free up disk space or fix the folder's "
            "permissions, or later jobs may fail.",
            config.working_tmp_folder,
            message,
        )
    if not tmp_ok:
        raise RuntimeError(f"Working temp folder is not healthy: {config.working_tmp_folder}")


def mark_running(job_manager: JobManager, job_id: str, job: Job, parked_reference: str | None) -> None:
    """Flip the job to RUNNING the moment it has its slot.

    Library enumeration / webhook resolution IS active work (real API calls that can take a while) and the user
    should see that reflected in the status. PENDING is reserved for jobs truly idle (queued at the gate, waiting
    retry backoff, or blocked by global pause). The dispatch start later is a no-op, since start_job is idempotent.

    Args:
        job_manager: The job manager.
        job_id: The job.
        job: Its row.
        parked_reference: The checkpoint of a parked job, or None.
    """
    if parked_reference or (job.config or {}).get("resource_wait"):
        job_manager.resume_parked_job(job_id)
    else:
        job_manager.start_job(job_id)


def results_job_of(job_manager: JobManager, job_id: str) -> str:
    """The job whose Files panel gets this job's rows.

    A retry job's rows go to its chain's head, which is the row the user sees. Without this a retry that registers a
    previously pending file would leave the head's panel showing the stale ``pending_registration`` row forever.
    """
    job = job_manager.get_job(job_id)
    head_id = (job.config or {}).get("parent_job_id") if job and (job.config or {}).get("is_retry") else None
    return head_id or job_id


def _file_result_recorder(job_manager: JobManager, job_id: str, results_job_id: str) -> Callable[..., None]:
    """The per-file result callback of a run."""
    # A retry's row replaces the file's earlier one, so the head's per-outcome cap must not drop it.
    is_retry_row = results_job_id != job_id

    def record(file_path: str, outcome: str, reason: str, worker: str, servers: list[dict] | None = None) -> None:
        job_manager.record_file_result(
            results_job_id, file_path, outcome, reason, worker, servers=servers, uncapped=is_retry_row
        )

    return record


def _progress_writer(job_manager: JobManager, job_id: str) -> Callable[..., None]:
    """The progress callback of a run."""

    def write(current: int, total: int, message: str, percent_override: float | None = None) -> None:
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

    return write


def process_files(
    job_manager: JobManager,
    job_id: str,
    job: Job,
    config: "Config",
    *,
    parked_reference: str | None,
    continuation: dict | None,
    give_back_slot: Callable[[], None],
) -> PreviewRun:
    """Run the job's files through the orchestrator, writing a Files-panel row for each.

    Args:
        job_manager: The job manager.
        job_id: The job.
        job: Its row.
        config: The config it runs with.
        parked_reference: The checkpoint a parked job was saved to, or None.
        continuation: That checkpoint, read.
        give_back_slot: Ends the job's start-up; safe to call twice.

    Returns:
        What the run left behind.
    """
    from ..processing.failures import clear_failures, get_failures
    from ..web.settings_manager import get_settings_manager
    from .file_results import set_file_result_callback
    from .orchestrator import run_processing

    settings = get_settings_manager()
    selected_gpus = build_selected_gpus(settings)
    mark_running(job_manager, job_id, job, parked_reference)
    mark_retry_chain_running(job_manager, job_id)
    job_manager.add_log(job_id, "INFO - Job started")
    # Clear the "Queued:" message so the UI shows the regular startup progress as soon as the slot is acquired.
    if not parked_reference:
        job_manager.update_progress(
            job_id,
            percent=0,
            processed_items=0,
            total_items=0,
            current_item="Starting: loading configuration...",
        )
    clear_failures()
    results_job_id = results_job_of(job_manager, job_id)
    # Keyed by job_id so concurrent jobs don't clobber each other's callbacks. Without this, a short job starting
    # mid-run would overwrite the long-running job's callback, and its ``set_file_result_callback(None)`` would
    # silence every later file result on the long-running job.
    set_file_result_callback(_file_result_recorder(job_manager, job_id, results_job_id), job_id=job_id)

    def on_dispatch_start() -> None:
        """Transition PENDING -> RUNNING when items are dispatched, and end start-up: the slot goes back."""
        try:
            job_manager.start_job(job_id)
        finally:
            give_back_slot()

    def on_pool_available(pool: Any) -> None:
        """Register the pool and fit it to the saved settings: the job's config can be older than them."""
        if pool is None:
            job_manager.clear_active_worker_pool(job_id)
            return
        job_manager.set_active_worker_pool(job_id, pool)
        fit_pool_to_settings(pool, get_settings_manager(), config)

    previous_failures = (continuation or {}).get("bookkeeping", {}).get("failures", [])

    def tracker_wait(dispatcher: Any, tracker: Any) -> None:
        from .parking import park_if_unavailable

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
        progress_callback=_progress_writer(job_manager, job_id),
        worker_callback=worker_cards(job_manager),
        item_complete_callback=_log_item_complete,
        cancel_check=lambda: job_manager.is_cancellation_requested(job_id),
        pause_check=lambda: job_manager.is_pause_requested(job_id) or get_settings_manager().processing_paused,
        freeze_check=job_freeze_check(job_manager, job_id),
        worker_pool_callback=on_pool_available,
        job_id=job_id,
        on_dispatch_start=on_dispatch_start,
        priority=job.priority,
        tracker_wait=tracker_wait,
        continuation=continuation,
    )
    set_file_result_callback(None, job_id=job_id)
    # A run that dispatched nothing still holds its start-up slot; the outcome handling and any
    # retry or follow-up job below run without one.
    give_back_slot()
    failures = [] if result.error else previous_failures + get_failures()
    return PreviewRun(result=result, failures=failures, results_job_id=results_job_id)
