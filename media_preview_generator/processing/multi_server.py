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

from collections.abc import Collection
from functools import partial
from typing import TYPE_CHECKING, cast

import requests

from ..output.plex_hash import SourceFileChangedError, SourceFingerprint, get_source_fingerprint, same_source
from ..rating_key import bare_rating_key
from ..servers.base import MediaServer, ServerType, chapter_thumbnails_on
from ..servers.ownership import find_library_matches, only_in_photo_libraries
from .generator import (
    CancellationError,
)
from .plex_refresh import wait_for_plex_refresh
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
) -> MultiServerResult:
    """Publish scrubber previews and independently complete enabled Plex chapters.

    Chapter planning never makes an indexed Plex item a prerequisite for
    BIF generation. Checking is read-only for chapters; a chapter-only job
    retains the existing worker permit without extracting interval frames.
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
    )
    enabled = {
        cfg.id: cfg
        for cfg in registry.configs()
        if cfg.enabled
        and cfg.type is ServerType.PLEX
        and chapter_thumbnails_on(cfg)
        and pin_includes(server_id_filter, cfg.id)
        and not only_in_photo_libraries(find_library_matches(canonical_path, [cfg]), [cfg])
    }
    if not enabled:
        return process_canonical_path_previews(canonical_path, registry, config, **options)

    from ..servers.plex_chapters import ChapterCode, ChapterError
    from .chapters import (
        ChapterOutcome,
        ChapterPlan,
        chapter_failure,
        chapter_work_needed,
        chapters_older,
        prepare_chapters,
        publish_chapters,
    )

    # A Regenerate retry also remakes the chapter thumbnails a server still owes, whose old ones would look finished.
    owed = config.retry_owed.get(canonical_path, {}) if config.regenerate_thumbnails else {}
    owed_chapters = {server_id for server_id, status in owed.items() if status in CHAPTER_PUBLISHER_STATUSES}

    def remakes_chapters(server_id: str) -> bool:
        return server_id in owed_chapters or regenerates(regenerate, server_id)

    # Per server: the job's (Plex item id, plan), or one per item when the job names none and the file is several.
    plans: dict[str, list[tuple[int | None, ChapterPlan]]] = {}
    planning_failures = {}

    def each_item(
        server: MediaServer, path: str, item_id: int | None, read: Callable[[int | None], ChapterPlan]
    ) -> list[tuple[int | None, ChapterPlan]]:
        """``read`` for the job's item; for a job that names none and a file Plex lists as several (two libraries, a
        double episode), for each of them, since each has its own chapter references."""
        try:
            return [(item_id, read(item_id))]
        except ChapterError as exc:
            if exc.code != ChapterCode.SEVERAL_ITEMS or item_id is not None:
                raise
            item_ids = cast("PlexServer", server).items_holding_file(path)
            if not item_ids:
                raise
            return [(each, read(each)) for each in item_ids]

    def preparing_chapters() -> None:
        if chapter_progress_callback:
            chapter_progress_callback({"stage": "preparing", "processed": 0, "total": 0, "ready": 0, "failed": 0})

    def prepare(path: str, fingerprint: SourceFingerprint | None = None) -> None:
        def plan_item(server: MediaServer, item_id: int | None) -> ChapterPlan:
            return prepare_chapters(
                server,
                enabled[server.id],
                path,
                config,
                item_id_hint=item_id,
                cancel_check=cancel_check,
                trust_server_hash=is_bulk_scan(source, config),
                regenerate=remakes_chapters(server.id),
                source_fingerprint=fingerprint,
                reuse_recent_checks=True,
            )

        preparing_chapters()
        for server, _adapter, hint in resolve_publishers(path, registry, item_id_by_server=item_id_by_server):
            if server.id not in enabled:
                continue
            try:
                bare = bare_rating_key(hint)
                bare_hint = int(bare) if bare else None
                plans[server.id] = each_item(server, path, bare_hint, partial(plan_item, server))
            except CancellationError:
                raise
            except (ChapterError, OSError, ValueError, RuntimeError, requests.RequestException) as exc:
                planning_failures[server.id] = chapter_failure(exc)

    # One stat serves the file-exists check and chapter planning. A path that cannot be stat'ed as a regular file
    # (missing, a folder) is left for the preview half to report.
    try:
        planned_fingerprint = get_source_fingerprint(canonical_path)
    except (OSError, ValueError):
        planned_fingerprint = None
    preview_fingerprint = None
    if planned_fingerprint is not None:
        prepare(canonical_path, planned_fingerprint)
        # Planning can take a while: the preview half stats the file again, so a file replaced or deleted meanwhile
        # is judged as it is now (a failed stat leaves the preview half to report it, as before).
        try:
            preview_fingerprint = get_source_fingerprint(canonical_path)
        except (OSError, ValueError):
            preview_fingerprint = None
    if chapter_progress_callback:
        chapter_progress_callback(None)
    result = process_canonical_path_previews(
        canonical_path, registry, config, source_fingerprint=preview_fingerprint, **options
    )
    # A preview that failed on another server leaves Plex's chapter thumbnails still to make. A source that changed
    # part-way does not: the whole file is retried.
    plex_has_preview = result.message != SOURCE_CHANGED_MESSAGE and any(
        publisher.server_id in enabled
        and publisher.status in PUBLISHED_LIKE_STATUSES | {PublisherStatus.SKIPPED_OUTPUT_EXISTS}
        for publisher in result.publishers
    )
    if result.status not in {
        MultiServerStatus.PUBLISHED,
        MultiServerStatus.SKIPPED,
        MultiServerStatus.NEEDS_GENERATION,
    } and not (result.status is MultiServerStatus.FAILED and plex_has_preview):
        return result
    if result.canonical_path != canonical_path:
        plans.clear()
        planning_failures.clear()
        prepare(result.canonical_path)
    if plans:
        preparing_chapters()
    redo_chapters_older = "chapter_thumbnails" in getattr(config, "redo_older", ())
    needs_chapters = any(
        chapter_work_needed(plan, regenerate=remakes_chapters(server_id), redo_older=redo_chapters_older)
        for server_id, item_plans in plans.items()
        for _item_id, plan in item_plans
    )
    if check_only and not needs_chapters:
        needs_chapters = any(
            publisher.plex_refresh_requested
            or not wait_for_plex_refresh(publisher.server_id, result.canonical_path, timeout=0)
            for publisher in result.publishers
            if publisher.server_id in plans
        )
    if check_only and (result.status is MultiServerStatus.NEEDS_GENERATION or needs_chapters):
        return MultiServerResult(
            result.canonical_path,
            MultiServerStatus.NEEDS_GENERATION,
            message="Enabled preview outputs need generation or registration",
        )
    if cancel_check and cancel_check():
        raise CancellationError("Chapter processing cancelled")

    def checked(plan: ChapterPlan) -> ChapterOutcome:
        if plan.target is None or not plan.target.chapters:
            return plan.outcome
        return ChapterOutcome("ready", len(plan.target.chapters), len(plan.target.chapters), "Chapter thumbnails ready")

    def publish_server(
        server_id: str, item_plans: list[tuple[int | None, ChapterPlan]]
    ) -> list[tuple[ChapterOutcome, bool]]:
        """Each item's (outcome, whether its chapters changed). The items share one folder, so a regeneration
        re-extracts the images once and the later items reuse them."""

        def reread(server: MediaServer, item_id: int | None) -> ChapterPlan:
            # Analyze replaces chapter references. Its completed request
            # must precede both the guarded snapshot and registration.
            return prepare_chapters(
                server,
                enabled[server_id],
                result.canonical_path,
                config,
                item_id_hint=item_id,
                cancel_check=cancel_check,
                trust_server_hash=is_bulk_scan(source, config),
                regenerate=remakes_chapters(server_id),
            )

        published = []
        regenerated = False
        for item_id, plan in item_plans:
            try:
                if not same_source(get_source_fingerprint(result.canonical_path), plan.source_fingerprint):
                    raise SourceFileChangedError("Source changed while waiting for Plex Analyze")
                # A file that became several items after planning (a new double episode Plex had not indexed yet).
                fresh = each_item(plan.server, result.canonical_path, item_id, partial(reread, plan.server))
            except CancellationError:
                raise
            except (ChapterError, OSError, ValueError, RuntimeError, requests.RequestException) as exc:
                published.append((chapter_failure(exc), False))
                continue
            for _each, fresh_plan in fresh:
                forced = remakes_chapters(server_id) and not regenerated
                # Items sharing a folder see its manifest at the new version once the first one has redone it.
                redo = forced or (redo_chapters_older and chapters_older(fresh_plan))
                try:
                    had_work = chapter_work_needed(fresh_plan, regenerate=redo)
                    outcome = publish_chapters(
                        fresh_plan,
                        config,
                        regenerate=redo,
                        cancel_check=cancel_check,
                        pause_check=pause_check,
                        ffmpeg_threads_override=ffmpeg_threads_override,
                        chapter_progress_callback=chapter_progress_callback,
                    )
                except CancellationError:
                    raise
                except (ChapterError, OSError, ValueError, RuntimeError, requests.RequestException) as exc:
                    published.append((chapter_failure(exc), False))
                    continue
                # Only an item with chapters extracts them; one Plex skipped leaves the regeneration to the next.
                regenerated = regenerated or (
                    forced and fresh_plan.target is not None and bool(fresh_plan.target.chapters)
                )
                published.append((outcome, had_work and outcome.status == "ready"))
        return published

    def combined(outcomes: list[ChapterOutcome]) -> ChapterOutcome:
        """The file's chapter outcome: an item still needing work (one that will be retried first), else a ready one."""
        unfinished = [outcome for outcome in outcomes if outcome.status in {"waiting", "pending", "failed"}]
        if unfinished:
            return next((outcome for outcome in unfinished if outcome.retryable), unfinished[0])
        return next((outcome for outcome in outcomes if outcome.status == "ready"), outcomes[0])

    changed = False
    incomplete = False
    scrubbers_existed = result.status is MultiServerStatus.SKIPPED
    for publisher in result.publishers:
        publisher_changed = False
        item_plans = plans.get(publisher.server_id)
        if item_plans is None and publisher.server_id not in planning_failures:
            continue
        if publisher.status not in PUBLISHED_LIKE_STATUSES | {PublisherStatus.SKIPPED_OUTPUT_EXISTS}:
            continue
        if item_plans is None:
            outcome = planning_failures[publisher.server_id]
        elif check_only:
            outcome = combined([checked(plan) for _item_id, plan in item_plans])
        else:
            if phase_callback:
                phase_callback(f"Chapter thumbnails for {publisher.server_name}…")
            preparing_chapters()
            try:
                refreshed = wait_for_plex_refresh(
                    publisher.server_id,
                    result.canonical_path,
                    required=publisher.plex_refresh_requested,
                    # A catch-up Analyze for a skipped preview queues behind the others; the file's chapters retry
                    # later instead of holding this worker.
                    timeout=30.0 if publisher.status is PublisherStatus.PUBLISHED else 0.0,
                    cancel_check=cancel_check,
                )
            except CancellationError:
                raise
            except (OSError, ValueError, RuntimeError, requests.RequestException) as exc:
                outcome = chapter_failure(exc)
            else:
                if not refreshed:
                    outcome = ChapterOutcome(
                        "waiting",
                        message="Waiting for Plex to analyse the file before adding chapter thumbnails",
                        retryable=True,
                    )
                else:
                    published = publish_server(publisher.server_id, item_plans)
                    outcome = combined([item_outcome for item_outcome, _ in published])
                    publisher_changed = any(item_changed for _, item_changed in published)
            changed = changed or publisher_changed
        publisher.artifacts = {
            "bif": {"status": publisher.status.value},
            "chapters": {**outcome.to_dict(), "updated": publisher_changed},
        }
        if outcome.status in {"waiting", "pending", "failed"}:
            publisher.status = (
                PublisherStatus.PUBLISHED_PENDING_CHAPTERS
                if outcome.status in {"waiting", "pending"}
                else PublisherStatus.PUBLISHED_CHAPTERS_FAILED
            )
            publisher.message = f"Preview ready; chapters {outcome.status}: {outcome.message}"
            incomplete = True
        elif publisher_changed and publisher.status is PublisherStatus.SKIPPED_OUTPUT_EXISTS:
            publisher.status = PublisherStatus.PUBLISHED
            publisher.message = "Preview ready; chapter thumbnails ready"
    if result.status is MultiServerStatus.FAILED:
        # The chapter outcome is on Plex's own row; the file stays failed for the server that has no preview.
        return result
    if changed:
        result.status = MultiServerStatus.PUBLISHED
    rewritten = None
    if incomplete:
        rewritten = "Previews ready; chapter thumbnails incomplete"
    elif changed and scrubbers_existed:
        # Counted as generated, so say the scrubber previews were reused rather than regenerated (#436).
        rewritten = "Chapter thumbnails updated; previews already existed"
    elif changed:
        rewritten = "Previews and chapter thumbnails ready"
    if rewritten is not None:
        result.message = with_folder_reasons(
            with_cut_short_note(rewritten, result.status, result.cut_short_s), result.publishers
        )
    return result
