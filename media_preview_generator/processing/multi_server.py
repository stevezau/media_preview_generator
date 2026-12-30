"""Multi-server processing entry point.

Path-centric orchestration that consumes the :class:`ServerRegistry` and
fans out a single FFmpeg pass to every server that owns the canonical
file. This is the *only* per-item entry point — webhooks, full-library
scans, and scheduled re-checks all dispatch through here.

Conceptual flow per call:

1. :func:`ServerRegistry.find_owning_servers` resolves the canonical
   path to every configured server whose enabled libraries cover it.
2. For each owning server, look up the adapter that matches the
   server's ``output.adapter`` setting (Plex bundle, Emby sidecar,
   Jellyfin trickplay tile-grid).
3. Run :func:`generate_images` **once** to produce JPG frames in a
   shared tmp directory keyed by ``hash(canonical_path)``.
4. Hand the resulting :class:`BifBundle` to each adapter's
   :meth:`compute_output_paths` and :meth:`publish`.
5. Trigger each server's refresh endpoint best-effort.

Errors from any single publisher are caught and recorded in the
per-publisher :class:`PublisherResult`; the others continue. The
overall :class:`MultiServerResult` aggregates status so the caller
can decide how to surface partial failures.
"""

from __future__ import annotations

import time
from collections.abc import Collection
from dataclasses import dataclass, replace
from functools import partial
from typing import TYPE_CHECKING, cast

import requests
from loguru import logger

from ..output.plex_hash import SourceFileChangedError, SourceFingerprint, get_source_fingerprint, same_source
from ..rating_key import bare_rating_key
from ..servers.base import MediaServer, ServerConfig, ServerType, chapter_thumbnails_on
from ..servers.ownership import find_library_matches, only_in_photo_libraries
from . import chapters
from .ffmpeg_exits import CancellationError
from .file_waits import FileMustWait
from .plex_refresh import is_plex_refresh_queued, wait_for_plex_refresh, wait_for_plex_turn
from .preview_publish import (
    is_bulk_scan,
    pin_includes,
    process_canonical_path_previews,
    regenerates,
    resolve_publishers,
)
from .publish_results import (
    PUBLISHED_LIKE_STATUSES,
    SOURCE_CHANGED_MESSAGE,
    MultiServerResult,
    MultiServerStatus,
    PublisherResult,
    PublisherStatus,
    with_cut_short_note,
    with_folder_reasons,
)
from .retry_queue import CHAPTER_PUBLISHER_STATUSES

if TYPE_CHECKING:
    from collections.abc import Callable

    from ..config import Config
    from ..servers.plex import PlexServer
    from ..servers.registry import ServerRegistry
    from .chapters import ChapterOutcome, ChapterPlan

# A server with one of these has the preview, so its chapter thumbnails can be made.
_PREVIEW_ON_DISK = PUBLISHED_LIKE_STATUSES | {PublisherStatus.SKIPPED_OUTPUT_EXISTS}
# How long a file is kept aside for Plex's Analyze. Past it the job ends and a retry adds the chapter thumbnails.
PLEX_ANALYSE_LIMIT_S = 300.0
# How many files may be ahead of it then: at up to 30 s each, Plex gets to it within the limit. With more, the worker
# waits here for up to ``PLEX_INLINE_WAIT_S``, or previews made faster than Plex analyses them would run into the limit.
FILES_AHEAD_AT_PLEX = 10
PLEX_INLINE_WAIT_S = 30.0
# Chapter outcomes that leave work to do.
_UNFINISHED = frozenset({"waiting", "pending", "failed"})


def _chapter_errors() -> tuple[type[Exception], ...]:
    """What reading or writing one item's chapters raises when it is that item's failure, not a bug."""
    from ..servers.plex_chapters import ChapterError

    return (ChapterError, OSError, ValueError, RuntimeError, requests.RequestException)


@dataclass(frozen=True)
class _ChapterJob:
    """What every chapter step of one dispatch reads."""

    # The Plex servers that make chapter thumbnails for this file, by id.
    servers: dict[str, ServerConfig]
    config: Config
    regenerate: bool | Collection[str]
    # Servers still owing chapter thumbnails that a Regenerate retry remakes: their old ones would look finished.
    owed: frozenset[str]
    trust_server_hash: bool
    cancel_check: Callable[[], bool] | None
    progress_callback: Callable[[dict | None], None] | None

    def remakes(self, server_id: str) -> bool:
        return server_id in self.owed or regenerates(self.regenerate, server_id)

    def report_preparing(self) -> None:
        if self.progress_callback:
            self.progress_callback({"stage": "preparing", "processed": 0, "total": 0, "ready": 0, "failed": 0})


# Per server: the job's (Plex item id, plan), or one per item when the job names none and the file is several.
_Plans = dict[str, list[tuple[int | None, "ChapterPlan"]]]


def _chapter_servers(
    canonical_path: str, registry: ServerRegistry, server_id_filter: str | Collection[str] | None
) -> dict[str, ServerConfig]:
    return {
        cfg.id: cfg
        for cfg in registry.configs()
        if cfg.enabled
        and cfg.type is ServerType.PLEX
        and chapter_thumbnails_on(cfg)
        and pin_includes(server_id_filter, cfg.id)
        and not only_in_photo_libraries(find_library_matches(canonical_path, [cfg]), [cfg])
    }


def _each_item(
    server: MediaServer, path: str, item_id: int | None, read: Callable[[int | None], ChapterPlan]
) -> list[tuple[int | None, ChapterPlan]]:
    """``read`` for the job's item; for a job that names none and a file Plex lists as several (two libraries, a
    double episode), for each of them, since each has its own chapter references."""
    from ..servers.plex_chapters import ChapterCode, ChapterError

    try:
        return [(item_id, read(item_id))]
    except ChapterError as exc:
        if exc.code != ChapterCode.SEVERAL_ITEMS or item_id is not None:
            raise
        item_ids = cast("PlexServer", server).items_holding_file(path)
        if not item_ids:
            raise
        return [(each, read(each)) for each in item_ids]


def _plan_chapters(
    job: _ChapterJob,
    path: str,
    registry: ServerRegistry,
    item_id_by_server: dict[str, str] | None,
    fingerprint: SourceFingerprint | None = None,
) -> tuple[_Plans, dict[str, ChapterOutcome]]:
    """Each chapter server's plans for ``path``, and the outcome of each server that couldn't be planned."""

    def plan_item(server: MediaServer, item_id: int | None) -> ChapterPlan:
        return chapters.prepare_chapters(
            server,
            job.servers[server.id],
            path,
            job.config,
            item_id_hint=item_id,
            cancel_check=job.cancel_check,
            trust_server_hash=job.trust_server_hash,
            regenerate=job.remakes(server.id),
            source_fingerprint=fingerprint,
            reuse_recent_checks=True,
        )

    plans: _Plans = {}
    failures: dict[str, ChapterOutcome] = {}
    job.report_preparing()
    for server, _adapter, hint in resolve_publishers(path, registry, item_id_by_server=item_id_by_server):
        if server.id not in job.servers:
            continue
        try:
            bare = bare_rating_key(hint)
            bare_hint = int(bare) if bare else None
            plans[server.id] = _each_item(server, path, bare_hint, partial(plan_item, server))
        except CancellationError:
            raise
        except _chapter_errors() as exc:
            failures[server.id] = chapters.chapter_failure(exc)
    return plans, failures


def _chapters_can_follow(result: MultiServerResult, chapter_servers: Collection[str]) -> bool:
    """Whether the preview outcome leaves Plex's chapter thumbnails to make.

    A preview that failed on another server does. A source that changed part-way does not: the whole file is retried.
    """
    if result.status in {MultiServerStatus.PUBLISHED, MultiServerStatus.SKIPPED, MultiServerStatus.NEEDS_GENERATION}:
        return True
    plex_has_preview = result.message != SOURCE_CHANGED_MESSAGE and any(
        publisher.server_id in chapter_servers and publisher.status in _PREVIEW_ON_DISK
        for publisher in result.publishers
    )
    return result.status is MultiServerStatus.FAILED and plex_has_preview


def _has_chapter_work(job: _ChapterJob, plans: _Plans, result: MultiServerResult) -> bool:
    """Whether a file checked without a worker has to be handed to one for its chapters."""

    redo_older = "chapter_thumbnails" in getattr(job.config, "redo_older", ())
    if any(
        chapters.chapter_work_needed(plan, regenerate=job.remakes(server_id), redo_older=redo_older)
        for server_id, item_plans in plans.items()
        for _item_id, plan in item_plans
    ):
        return True
    return any(
        publisher.plex_refresh_requested
        or not wait_for_plex_refresh(publisher.server_id, result.canonical_path, timeout=0)
        for publisher in result.publishers
        if publisher.server_id in plans
    )


def _planned_outcome(plan: ChapterPlan) -> chapters.ChapterOutcome:
    """What a checking run reports for an item without publishing anything."""

    if plan.target is None or not plan.target.chapters:
        return plan.outcome
    return chapters.ChapterOutcome(
        "ready", len(plan.target.chapters), len(plan.target.chapters), "Chapter thumbnails ready"
    )


def _combined_outcome(outcomes: list[ChapterOutcome]) -> ChapterOutcome:
    """The file's chapter outcome: an item still needing work (one that will be retried first), else a ready one."""
    unfinished = [outcome for outcome in outcomes if outcome.status in _UNFINISHED]
    if unfinished:
        return next((outcome for outcome in unfinished if outcome.retryable), unfinished[0])
    return next((outcome for outcome in outcomes if outcome.status == "ready"), outcomes[0])


def _publish_server_chapters(
    job: _ChapterJob,
    server_id: str,
    path: str,
    item_plans: list[tuple[int | None, ChapterPlan]],
    *,
    pause_check,
    ffmpeg_threads_override: int | None,
) -> list[tuple[ChapterOutcome, bool]]:
    """Each item's (outcome, whether its chapters changed). The items share one folder, so a regeneration re-extracts
    the images once and the later items reuse them."""

    def reread(server: MediaServer, item_id: int | None) -> ChapterPlan:
        # Analyze replaces chapter references. Its completed request
        # must precede both the guarded snapshot and registration.
        return chapters.prepare_chapters(
            server,
            job.servers[server_id],
            path,
            job.config,
            item_id_hint=item_id,
            cancel_check=job.cancel_check,
            trust_server_hash=job.trust_server_hash,
            regenerate=job.remakes(server_id),
        )

    redo_older = "chapter_thumbnails" in getattr(job.config, "redo_older", ())
    published: list[tuple[ChapterOutcome, bool]] = []
    regenerated = False
    for item_id, plan in item_plans:
        try:
            if not same_source(get_source_fingerprint(path), plan.source_fingerprint):
                raise SourceFileChangedError("Source changed while waiting for Plex Analyze")
            # A file that became several items after planning (a new double episode Plex had not indexed yet).
            fresh = _each_item(plan.server, path, item_id, partial(reread, plan.server))
        except CancellationError:
            raise
        except _chapter_errors() as exc:
            published.append((chapters.chapter_failure(exc), False))
            continue
        for _each, fresh_plan in fresh:
            forced = job.remakes(server_id) and not regenerated
            # Items sharing a folder see its manifest at the new version once the first one has redone it.
            redo = forced or (redo_older and chapters.chapters_older(fresh_plan))
            try:
                had_work = chapters.chapter_work_needed(fresh_plan, regenerate=redo)
                outcome = chapters.publish_chapters(
                    fresh_plan,
                    job.config,
                    regenerate=redo,
                    cancel_check=job.cancel_check,
                    pause_check=pause_check,
                    ffmpeg_threads_override=ffmpeg_threads_override,
                    chapter_progress_callback=job.progress_callback,
                )
            except CancellationError:
                raise
            except _chapter_errors() as exc:
                published.append((chapters.chapter_failure(exc), False))
                continue
            # Only an item with chapters extracts them; one Plex skipped leaves the regeneration to the next.
            regenerated = regenerated or (forced and fresh_plan.target is not None and bool(fresh_plan.target.chapters))
            published.append((outcome, had_work and outcome.status == "ready"))
    return published


def _has_no_chapters(path: str, item_plans: list[tuple[int | None, ChapterPlan]]) -> bool:
    """Whether planning found that the video itself has no chapters, so Plex's Analyze won't bring any."""
    now = _regular_file_fingerprint(path)
    return now is not None and all(
        plan.outcome.status == "none" and same_source(now, plan.source_fingerprint) for _item_id, plan in item_plans
    )


def _make_server_chapters(
    job: _ChapterJob,
    publisher: PublisherResult,
    path: str,
    item_plans: list[tuple[int | None, ChapterPlan]],
    *,
    plex_wait_s: float,
    phase_callback,
    pause_check,
    ffmpeg_threads_override: int | None,
) -> tuple[chapters.ChapterOutcome, bool]:
    """Wait for Plex's Analyze of the file, then publish its chapters: (outcome, whether any changed)."""

    if _has_no_chapters(path, item_plans):
        return _combined_outcome([plan.outcome for _item_id, plan in item_plans]), False
    if phase_callback:
        phase_callback(f"Chapter thumbnails for {publisher.server_name}…")
    job.report_preparing()
    try:
        refreshed = wait_for_plex_refresh(
            publisher.server_id,
            path,
            required=publisher.plex_refresh_requested,
            # A catch-up Analyze for a skipped preview queues behind the others; the file's chapters retry
            # later instead of holding this worker.
            timeout=plex_wait_s if publisher.status is PublisherStatus.PUBLISHED else 0.0,
            cancel_check=job.cancel_check,
        )
    except CancellationError:
        raise
    except (OSError, ValueError, RuntimeError, requests.RequestException) as exc:
        return chapters.chapter_failure(exc), False
    if not refreshed:
        waiting = chapters.ChapterOutcome(
            "waiting",
            message="Waiting for Plex to analyse the file before adding chapter thumbnails",
            retryable=True,
        )
        return waiting, False
    published = _publish_server_chapters(
        job,
        publisher.server_id,
        path,
        item_plans,
        pause_check=pause_check,
        ffmpeg_threads_override=ffmpeg_threads_override,
    )
    outcome = _combined_outcome([item_outcome for item_outcome, _ in published])
    return outcome, any(item_changed for _, item_changed in published)


def _record_chapters(publisher: PublisherResult, outcome: ChapterOutcome, changed: bool) -> bool:
    """Put the chapter outcome on the server's row; True when its chapters are still to be made."""
    publisher.artifacts = {
        "bif": {"status": publisher.status.value},
        "chapters": {**outcome.to_dict(), "updated": changed},
    }
    if outcome.status in _UNFINISHED:
        publisher.status = (
            PublisherStatus.PUBLISHED_PENDING_CHAPTERS
            if outcome.status in {"waiting", "pending"}
            else PublisherStatus.PUBLISHED_CHAPTERS_FAILED
        )
        publisher.message = f"Preview ready; chapters {outcome.status}: {outcome.message}"
        return True
    if changed and publisher.status is PublisherStatus.SKIPPED_OUTPUT_EXISTS:
        publisher.status = PublisherStatus.PUBLISHED
        publisher.message = "Preview ready; chapter thumbnails ready"
    return False


def _rewrite_for_chapters(result: MultiServerResult, *, changed: bool, incomplete: bool) -> None:
    """Make the file's status and message count its chapter thumbnails."""
    previews_existed = result.status is MultiServerStatus.SKIPPED
    if changed:
        result.status = MultiServerStatus.PUBLISHED
    if incomplete:
        message = "Previews ready; chapter thumbnails incomplete"
    elif changed and previews_existed:
        # Counted as generated, so say the scrubber previews were reused rather than regenerated (#436).
        message = "Chapter thumbnails updated; previews already existed"
    elif changed:
        message = "Previews and chapter thumbnails ready"
    else:
        return
    result.message = with_folder_reasons(
        with_cut_short_note(message, result.status, result.cut_short_s), result.publishers
    )


def _regular_file_fingerprint(path: str) -> SourceFingerprint | None:
    """The file's stat, or None for a path that isn't a readable regular file (missing, a folder)."""
    try:
        return get_source_fingerprint(path)
    except (OSError, ValueError):
        return None


def _free_the_worker_while_plex_analyses(
    job: _ChapterJob, result: MultiServerResult, plans: _Plans, planning_failures: dict[str, ChapterOutcome]
) -> None:
    """Hand the file back when its chapter thumbnails have to wait for a Plex server's Analyze of it.

    Raises:
        CancellationError: The job was cancelled while Plex had many files to analyse first.
        FileMustWait: Its ``resume`` makes the chapter thumbnails and returns the whole file's result.
    """
    path = result.canonical_path
    waiting = [
        publisher
        for publisher in result.publishers
        if publisher.status is PublisherStatus.PUBLISHED
        and publisher.server_id in plans
        and is_plex_refresh_queued(publisher.server_id, path)
        and not _has_no_chapters(path, plans[publisher.server_id])
    ]
    if not waiting:
        return
    deadline = time.monotonic() + PLEX_INLINE_WAIT_S
    for publisher in waiting:
        wait_for_plex_turn(
            publisher.server_id,
            path,
            ahead=FILES_AHEAD_AT_PLEX,
            timeout=deadline - time.monotonic(),
            cancel_check=job.cancel_check,
        )

    def resume(*, cancel_check, progress_callback, **callbacks) -> MultiServerResult:
        resumed = replace(job, cancel_check=cancel_check, progress_callback=progress_callback)
        return _finish_chapters(resumed, result, plans, planning_failures, plex_wait_s=0.0, **callbacks)

    logger.info(
        "{}: the preview is ready. Its chapter thumbnails follow once {} has analysed the file; the worker takes "
        "other files meanwhile.",
        path,
        " and ".join(publisher.server_name for publisher in waiting),
    )
    raise FileMustWait(
        "Plex",
        lambda: not any(is_plex_refresh_queued(publisher.server_id, path) for publisher in waiting),
        PLEX_ANALYSE_LIMIT_S,
        resume=resume,
        result=result,
    )


def _finish_chapters(
    job: _ChapterJob,
    result: MultiServerResult,
    plans: _Plans,
    planning_failures: dict[str, ChapterOutcome],
    *,
    plex_wait_s: float,
    check_only: bool = False,
    phase_callback=None,
    pause_check=None,
    ffmpeg_threads_override: int | None = None,
) -> MultiServerResult:
    """Make the file's chapter thumbnails and put their outcome on ``result``, which is returned.

    Args:
        job: The dispatch.
        result: The file's preview outcome.
        plans: Each chapter server's plans.
        planning_failures: The outcome of each server that couldn't be planned.
        plex_wait_s: How long to wait here for a Plex server that still has to analyse the file.
        check_only: Report what planning found and publish nothing.
        phase_callback: Told what the worker is doing.
        pause_check: Whether the job is paused.
        ffmpeg_threads_override: FFmpeg's thread count.

    Raises:
        CancellationError: The job was cancelled.
    """
    changed = False
    incomplete = False
    for publisher in result.publishers:
        item_plans = plans.get(publisher.server_id)
        if item_plans is None and publisher.server_id not in planning_failures:
            continue
        if publisher.status not in _PREVIEW_ON_DISK:
            continue
        publisher_changed = False
        if item_plans is None:
            outcome = planning_failures[publisher.server_id]
        elif check_only:
            outcome = _combined_outcome([_planned_outcome(plan) for _item_id, plan in item_plans])
        else:
            outcome, publisher_changed = _make_server_chapters(
                job,
                publisher,
                result.canonical_path,
                item_plans,
                plex_wait_s=plex_wait_s,
                phase_callback=phase_callback,
                pause_check=pause_check,
                ffmpeg_threads_override=ffmpeg_threads_override,
            )
            changed = changed or publisher_changed
        incomplete = _record_chapters(publisher, outcome, publisher_changed) or incomplete
    # A file failed for a server with no preview stays failed; the chapter outcome is on Plex's own row.
    if result.status is not MultiServerStatus.FAILED:
        _rewrite_for_chapters(result, changed=changed, incomplete=incomplete)
    return result


def process_canonical_path(
    canonical_path: str,
    registry: ServerRegistry,
    config: Config,
    *,
    item_id_by_server: dict[str, str] | None = None,
    gpu: str | None = None,
    gpu_device_path: str | None = None,
    progress_callback=None,
    ffmpeg_threads_override: int | None = None,
    cancel_check=None,
    pause_check=None,
    regenerate: bool | Collection[str] = False,
    server_id_filter: str | Collection[str] | None = None,
    phase_callback=None,
    chapter_progress_callback=None,
    deleted_paths: list[str] | None = None,
    source: str | None = None,
    check_only: bool = False,
    may_wait: bool = False,
) -> MultiServerResult:
    """Publish scrubber previews and independently complete enabled Plex chapters.

    Chapter planning never makes an indexed Plex item a prerequisite for
    BIF generation. Checking is read-only for chapters; a chapter-only job
    retains the existing worker permit without extracting interval frames.

    ``may_wait`` is for a caller that can keep the file aside: without it, the calls below wait here instead.

    Raises:
        FileMustWait: With ``may_wait``, another job is making this file's previews, or Plex has to analyse the file
            before its chapter thumbnails can be added.
    """
    options = dict(
        item_id_by_server=item_id_by_server,
        gpu=gpu,
        gpu_device_path=gpu_device_path,
        progress_callback=progress_callback,
        ffmpeg_threads_override=ffmpeg_threads_override,
        cancel_check=cancel_check,
        pause_check=pause_check,
        regenerate=regenerate,
        server_id_filter=server_id_filter,
        phase_callback=phase_callback,
        deleted_paths=deleted_paths,
        source=source,
        check_only=check_only,
        may_wait=may_wait,
    )
    chapter_servers = _chapter_servers(canonical_path, registry, server_id_filter)
    if not chapter_servers:
        return process_canonical_path_previews(canonical_path, registry, config, **options)

    owed = config.retry_owed.get(canonical_path, {}) if config.regenerate_thumbnails else {}
    job = _ChapterJob(
        servers=chapter_servers,
        config=config,
        regenerate=regenerate,
        owed=frozenset(server_id for server_id, status in owed.items() if status in CHAPTER_PUBLISHER_STATUSES),
        trust_server_hash=is_bulk_scan(source, config),
        cancel_check=cancel_check,
        progress_callback=chapter_progress_callback,
    )
    # One stat serves the file-exists check and chapter planning. The preview half reports a path that can't be read.
    planned_fingerprint = _regular_file_fingerprint(canonical_path)
    plans: _Plans = {}
    planning_failures: dict[str, ChapterOutcome] = {}
    preview_fingerprint = None
    if planned_fingerprint is not None:
        plans, planning_failures = _plan_chapters(job, canonical_path, registry, item_id_by_server, planned_fingerprint)
        # Planning can take a while: the preview half is given a new stat, so a file replaced or deleted meanwhile is
        # judged as it is now.
        preview_fingerprint = _regular_file_fingerprint(canonical_path)
    if chapter_progress_callback:
        chapter_progress_callback(None)
    result = process_canonical_path_previews(
        canonical_path, registry, config, source_fingerprint=preview_fingerprint, **options
    )
    if not _chapters_can_follow(result, chapter_servers):
        return result
    if result.canonical_path != canonical_path:
        plans, planning_failures = _plan_chapters(job, result.canonical_path, registry, item_id_by_server)
    if plans:
        job.report_preparing()
    if check_only:
        if result.status is MultiServerStatus.NEEDS_GENERATION or _has_chapter_work(job, plans, result):
            return MultiServerResult(
                result.canonical_path,
                MultiServerStatus.NEEDS_GENERATION,
                message="Enabled preview outputs need generation or registration",
            )
    if cancel_check and cancel_check():
        raise CancellationError("Chapter processing cancelled")

    if may_wait and not check_only:
        _free_the_worker_while_plex_analyses(job, result, plans, planning_failures)
    return _finish_chapters(
        job,
        result,
        plans,
        planning_failures,
        plex_wait_s=PLEX_INLINE_WAIT_S,
        check_only=check_only,
        phase_callback=phase_callback,
        pause_check=pause_check,
        ffmpeg_threads_override=ffmpeg_threads_override,
    )
