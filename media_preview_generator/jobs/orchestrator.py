"""Core processing workflow for video preview generation.

Contains run_processing() which orchestrates Plex library scanning,
media item dispatch, and worker pool management.  Used exclusively
by the web layer (job_runner.py).
"""

import os
import random
import shutil
from collections.abc import Callable, Collection, Iterator
from datetime import datetime
from typing import TYPE_CHECKING, Any, cast

from loguru import logger

from ..job_kinds import JOB_KIND_INTRO_CREDITS, JOB_KIND_LOUDNESS, JOB_KIND_VOICE
from ..markers.models import utcnow as _utcnow
from ..processing._shared import LibrariesNotListedError
from ..processing.generator import ProcessingResult, clear_failures, log_failure_summary
from ..processing.retry_queue import CHAPTER_PUBLISHER_STATUSES, PENDING_PUBLISHER_STATUSES, publisher_needs_retry
from ..scan_filters import ScanFilters
from ..servers.ownership import find_owning_servers, webhook_path_candidates
from .checkpoints import checkpoint_items
from .group_runtime import refresh_worker_groups
from .parking import JobParked
from .worker import JOB_LOG_SKIP, WorkerPool

if TYPE_CHECKING:
    from ..config import Config
    from ..processing.multi_server import MultiServerResult, MultiServerStatus
    from ..processing.types import ProcessableItem
    from ..servers import ServerConfig, ServerRegistry
    from ..servers.ownership import OwnershipMatch


def _exists(path: str) -> bool:
    """``os.path.exists`` that treats a path the filesystem refuses (too long, odd characters) as absent."""
    try:
        return os.path.exists(path)
    except OSError:
        return False


def _resolve_webhook_path_to_canonical(
    path: str, server_configs: list, *, log_resolution: bool = True
) -> tuple[str, list]:
    """Resolve a webhook-source path to a canonical server-view path + its owners.

    Sonarr/Radarr emit paths in their own view (e.g. ``/data/TV Shows/X.mkv``)
    which won't match a server's library ``remote_paths`` (e.g.
    ``/disk/TV Shows``) until translated through the server's
    ``path_mappings`` ``webhook_prefixes`` list. Calling
    :func:`find_owning_servers` with the raw webhook path silently
    misses every install where the webhook source and the media-
    server use different mount roots — including the downstream
    ownership check inside ``process_canonical_path``, which uses the
    canonical path stored on the :class:`ProcessableItem` directly.

    Returns ``(canonical_path, matches)``:

    * ``canonical_path`` — the path form to store on the
      ``ProcessableItem``. Picked from the candidates by preferring,
      in order: (1) a candidate that exists on disk via
      :func:`os.path.exists` so frame extraction can read the source,
      (2) any candidate that owners agree on, (3) the raw input.
    * ``matches`` — the **aggregated** deduplicated list of
      :class:`~servers.ownership.OwnershipMatch` across EVERY
      candidate, so owners whose libraries matched a different candidate
      are not dropped. On a heterogeneous-mount install (Plex on
      ``/disk``, Emby on ``/em-media``, both with
      ``webhook_prefixes=['/data']``), returning at the first match
      would publish to Plex only.

    Tries the raw path first (the dominant case for installs without
    webhook_prefixes mappings), then every translated candidate.

    ``log_resolution`` controls whether the per-path mapping breadcrumb
    (the INFO "webhook X → resolved Y" line and the fallback WARNING) is
    emitted. A caller that only looks ahead at a path passes ``False`` so the
    detail isn't logged twice. When run on a job thread these lines
    are captured into the per-job log, surfacing path mappings in the UI.
    """
    if not path or not server_configs:
        return path, []

    # Shared with the Intro & Credits triggers (markers/triggers.py) so the two can't drift apart.
    candidate_paths = webhook_path_candidates(path, server_configs)

    # Aggregate owners across ALL candidates that match. Track which
    # candidate each owner came from so we can pick a canonical path
    # form that at least one owner agrees on.
    seen_servers: set[str] = set()
    aggregated: list = []
    matching_candidates: list[str] = []
    for candidate in candidate_paths:
        owners = find_owning_servers(candidate, server_configs)
        if not owners:
            continue
        if candidate not in matching_candidates:
            matching_candidates.append(candidate)
        for match in owners:
            if match.server_id in seen_servers:
                continue
            seen_servers.add(match.server_id)
            aggregated.append(match)

    if not aggregated:
        return path, []

    # Canonical-path picker:
    #   1. If a matching candidate exists on disk, pick that. Frame
    #      extraction reads from this path, so on multi-disk installs
    #      (file lives on /disk2 but /disk is the first
    #      mapping) we MUST pick the disk that actually has the file
    #      or FFmpeg fails with "no such file or directory".
    #   2. Otherwise pick the first candidate any owner matched. Beats
    #      the raw input because the raw is usually the source-side
    #      view (Sonarr's /data/...) which the publishers' downstream
    #      ownership check (registry.find_owning_servers) doesn't
    #      translate.
    canonical = next((cand for cand in matching_candidates if _exists(cand)), None)
    if canonical is None:
        # Owners matched, so the mapping is correct — yet none of the mapped
        # disks hold the file. That's the stale-bind-mount / unmounted-volume
        # signature (or a still-copying file), NOT a mapping typo. Log the
        # full candidate set so the operator can see we probed every backing
        # disk before falling back; "missing on every mapped disk for a file
        # that's clearly on the host" points straight at a container mount
        # problem.
        canonical = matching_candidates[0]
        # A folder that's there but lacks the file is a file that left it (Sonarr replaced it, so the webhook names
        # the old file) or hasn't arrived yet: the dispatch reports that on its own. Only a missing folder too is the
        # mount problem worth a WARNING.
        folder_present = any(_exists(os.path.dirname(cand)) for cand in matching_candidates)
        if log_resolution and folder_present:
            logger.info(
                "Path mapping: webhook {!r} matched {}'s library, but the file isn't in its folder on any mapped disk "
                "(replaced or not there yet). Checked {}. Falling back to {!r}.",
                path,
                _owner_label(aggregated, server_configs),
                ", ".join(matching_candidates),
                canonical,
            )
        elif log_resolution:
            logger.warning(
                "Path mapping: webhook {!r} matched {}'s library but isn't on any mapped disk. "
                "Checked {}. Falling back to {!r}. If the file is on the host, the media volume may not "
                "be mounted inside this container (stale bind-mount or unmounted volume).",
                path,
                _owner_label(aggregated, server_configs),
                ", ".join(matching_candidates),
                canonical,
            )
    elif log_resolution and canonical != path:
        logger.info(
            "Path mapping: webhook {!r} → resolved {!r} (owner: {})",
            path,
            canonical,
            _owner_label(aggregated, server_configs),
        )
    else:
        logger.debug("Webhook path resolved: {!r} → {!r}", path, canonical)
    return canonical, aggregated


def _owner_label(matches: list, server_configs: list) -> str:
    """Human-readable owner names for a mapping breadcrumb.

    Prefers the configured server ``name`` over the opaque ``server_id``
    so the per-job log reads "Plex" instead of a 32-char hex id.
    """
    name_by_id = {cfg.id: (cfg.name or cfg.id) for cfg in server_configs}
    names = sorted({name_by_id.get(m.server_id, m.server_id) for m in matches})
    return ", ".join(names) if names else "no server"


def _outcome_for_multi_server_status(status: "MultiServerStatus") -> ProcessingResult:
    """Map a :class:`MultiServerStatus` to the ProcessingResult a file's row and counters use.

    The one mapping for both stages: the dispatcher's checking stage (which calls ``process_canonical_path`` without a
    :class:`Worker`) and ``Worker._process_item`` both record through it, so a file gets the same outcome string
    whichever stage finished it. ``SKIPPED_FILE_NOT_FOUND`` keeps its own outcome in both, since job_runner's retry
    scan looks for it.
    """
    from ..processing.multi_server import MultiServerStatus

    if status is MultiServerStatus.PUBLISHED:
        return ProcessingResult.GENERATED
    if status is MultiServerStatus.SKIPPED:
        return ProcessingResult.SKIPPED_BIF_EXISTS
    if status is MultiServerStatus.SKIPPED_NOT_INDEXED:
        return ProcessingResult.SKIPPED_NOT_INDEXED
    if status is MultiServerStatus.SKIPPED_FILE_NOT_FOUND:
        return ProcessingResult.SKIPPED_FILE_NOT_FOUND
    if status is MultiServerStatus.SKIPPED_SOURCE_GONE:
        return ProcessingResult.SKIPPED_SOURCE_GONE
    if status is MultiServerStatus.NO_OWNERS:
        return ProcessingResult.NO_MEDIA_PARTS
    return ProcessingResult.FAILED


def _publisher_rows_from_result(
    result: "MultiServerResult | None", canonical_path: str, registry: "ServerRegistry | None" = None
) -> list[dict]:
    """Flatten a MultiServerResult into wire-friendly publisher rows for Job UI.

    Persisted on Job.publishers so the dashboard can render
    "this file: Plex ✓, Emby ✗" without re-grepping the log stream. The one row builder for both stages: the
    checking stage and :meth:`Worker._process_item`.

    Args:
        result: The file's dispatch result; None yields no rows.
        canonical_path: The file the rows are about. The Job modal groups rows by it.
        registry: Where each server's type (the badge palette) is looked up; None leaves it empty.

    Returns:
        One row per publisher.
    """
    rows = []
    for pub in (result.publishers or []) if result is not None else []:
        server_cfg = registry.get_config(pub.server_id) if registry is not None else None
        server_type = getattr(server_cfg.type, "value", server_cfg.type) if server_cfg is not None else ""
        rows.append(
            {
                "server_id": pub.server_id,
                "server_name": pub.server_name,
                "server_type": str(server_type or "").lower(),
                "adapter_name": pub.adapter_name,
                "status": getattr(pub.status, "value", str(pub.status)),
                "message": pub.message or "",
                "canonical_path": canonical_path,
                # Frame provenance ("extracted" | "cache_hit" | "output_existed")
                # so the Job UI can render a distinct badge when frames were
                # reused across a sibling-server webhook.
                "frame_source": getattr(pub, "frame_source", None) or "extracted",
                # output_paths feeds the BIF-viewer deep-link in the Files
                # panel (record_file_result + job_modal.js): a title search can pick the wrong episode.
                "output_paths": [str(op) for op in (getattr(pub, "output_paths", None) or [])],
                "artifacts": getattr(pub, "artifacts", {}),
            }
        )
    return rows


# Per-(server, path) precedence for picking the "most informative"
# publisher status across all attempts in a retry chain. Lower rank wins.
#
# The best status wins, not the latest: a retry re-checks servers that already
# published and reports ``skipped_output_exists``, which would otherwise turn
# every freshly generated preview into "already existed" on the job.
#
# A pending status is dropped first when a later attempt of that server and path
# ended with a final one (see :func:`_best_publisher_status`), so a retry that
# failed shows as failed rather than as still waiting.
#
# ``published → failed`` keeps ``published``. Retries fire only for pending
# publishers, so a published one is never re-evaluated into a failure. If that
# changes, rank ``published`` below ``failed``
# (``test_published_then_failed_keeps_published_documents_assumption``).
_PUBLISHER_STATUS_PRECEDENCE: dict[str, int] = {
    "published": 0,
    "skipped_output_exists": 1,
    "published_pending_registration": 2,
    "published_pending_chapters": 2,
    "published_chapters_failed": 2,
    "skipped_not_indexed": 3,
    "skipped_not_in_library": 4,
    "failed": 5,
}

# Publisher statuses whose frame_source actually describes a frame outcome
# (Generated=extracted / Reused=cache_hit / Already-Existed=output_existed).
# Every PublisherResult carries a default ``frame_source="extracted"`` even for
# not-indexed / no-owners / no-frames skips, so the per-server frame_sources
# tally MUST gate on status — otherwise a not-indexed skip is mislabeled as
# "Generated". Both the live fold (fold_publisher_rows_into_aggregate) and the
# completed-chain merge gate on this set so the two views stay in lock-step.
_FRAME_PROVENANCE_STATUSES: frozenset[str] = frozenset(
    {
        "published",
        "published_pending_registration",
        "published_pending_chapters",
        "published_chapters_failed",
        "skipped_output_exists",
    }
)

# Statuses whose rows share one server-wide reason (Intro & Credits skips: plugin missing, Plex database not
# writable). The aggregate keeps that reason once per server so the job row can say why, instead of every file row
# repeating it. Failure text is left out: it can carry exception detail. Preview statuses aren't listed, so the
# preview aggregate keeps its shape.
_AGGREGATE_MESSAGE_STATUSES: frozenset[str] = frozenset({"markers_skipped"})


def _best_publisher_status(statuses: list[str]) -> str:
    """Return the most informative status from a list of attempts, oldest first.

    A pending status followed by a final one is superseded by it. Unknown statuses sort to the end (rank 99) so they only win if no
    known status was observed. The list is expected to be non-empty;
    callers should skip empty lists before calling.
    """
    # A later chapter failure must not be hidden by an earlier successful
    # BIF. Chapter-aware rows describe the complete enabled output set.
    if any(s in {"published_pending_chapters", "published_chapters_failed"} for s in statuses):
        return statuses[-1]
    last_final = max((i for i, s in enumerate(statuses) if s not in PENDING_PUBLISHER_STATUSES), default=0)
    current = [s for i, s in enumerate(statuses) if i >= last_final or s not in PENDING_PUBLISHER_STATUSES]
    return min(current, key=lambda s: _PUBLISHER_STATUS_PRECEDENCE.get(s, 99))


def _chapter_result_bucket(row: dict) -> str | None:
    """Classify chapter work without treating reused scrubber frames as reused chapters."""
    artifacts = row.get("artifacts")
    chapter = artifacts.get("chapters") if isinstance(artifacts, dict) else None
    if isinstance(chapter, dict):
        status = chapter.get("status")
        if status == "ready":
            updated = chapter.get("updated")
            if type(updated) is bool:
                return "updated" if updated else "already_existed"
            if row.get("status") == "skipped_output_exists":
                return "already_existed"
            bif = cast(dict, artifacts).get("bif")
            if (
                row.get("status") == "published"
                and isinstance(bif, dict)
                and bif.get("status") == "skipped_output_exists"
            ):
                return "updated"
            return "ready"
        if status in {"none", "skipped", "waiting", "failed"}:
            return status
        if status == "pending":
            return "incomplete"
    status_key: Any = row.get("status")
    return {"published_chapters_failed": "failed", "published_pending_chapters": "incomplete"}.get(status_key)


def merge_chain_publishers_best_per_path(file_results: list[dict]) -> list[dict]:
    """Aggregate per-(server, path) publisher outcomes across a chain's attempts.

    ``file_results`` is the JSONL of dispatches recorded by ``_file_result_cb``
    for the chain's head and every retry child — typically obtained from
    ``JobManager.get_file_results(chain_head_id, dedup_by_path=False)``.

    Returns the publisher rows in the same shape as
    ``fold_publisher_rows_into_aggregate`` produces (id/name/type/counts plus
    a per-server ``frame_sources`` tally), but with one row per (server, path)
    folded using the ``_PUBLISHER_STATUS_PRECEDENCE`` "best wins" rule rather
    than the original "latest dedup wins". See the module-level constant
    docstring for the bug this fixes.
    """
    # (server_id, path) → list of (status, frame_source, retryable, chapter bucket) in observation order
    per_server_path: dict[tuple[str, str], list[tuple[str, str, bool, str | None]]] = {}
    # server_id → metadata for the result rows (name / type)
    server_meta: dict[str, dict] = {}

    for fr in file_results:
        if not isinstance(fr, dict):
            continue
        path = fr.get("file") or fr.get("canonical_path") or fr.get("path") or ""
        for s in fr.get("servers") or []:
            if not isinstance(s, dict):
                continue
            sid = s.get("id") or s.get("server_id") or ""
            if not sid:
                continue
            status = s.get("status") or ""
            if not status:
                continue
            per_server_path.setdefault((sid, path), []).append(
                (status, s.get("frame_source") or "", publisher_needs_retry(s), _chapter_result_bucket(s))
            )
            # Late-arriving name/type wins over an empty one (matches
            # fold_publisher_rows_into_aggregate's protection against
            # the first row carrying only an id).
            meta = server_meta.setdefault(sid, {"server_name": "", "server_type": ""})
            if not meta["server_name"]:
                meta["server_name"] = s.get("name") or s.get("server_name") or ""
            if not meta["server_type"]:
                meta["server_type"] = (s.get("type") or s.get("server_type") or "").lower()

    aggregate: dict[str, dict] = {}
    for (sid, _path), observations in per_server_path.items():
        statuses = [st for st, _, _, _ in observations]
        best = _best_publisher_status(statuses)
        entry = aggregate.setdefault(
            sid,
            {
                "server_id": sid,
                "server_name": server_meta.get(sid, {}).get("server_name", ""),
                "server_type": server_meta.get(sid, {}).get("server_type", ""),
                "counts": {},
            },
        )
        entry["counts"][best] = entry["counts"].get(best, 0) + 1
        if best in CHAPTER_PUBLISHER_STATUSES:
            eligible = entry.setdefault("retryable_counts", {})
            eligible[best] = eligible.get(best, 0) + int(observations[-1][2])
        chapter_bucket = observations[-1][3]
        if chapter_bucket in {"ready", "already_existed"} and any(o[3] == "updated" for o in observations):
            chapter_bucket = "updated"
        if chapter_bucket:
            chapter_counts = entry.setdefault("chapter_counts", {})
            chapter_counts[chapter_bucket] = chapter_counts.get(chapter_bucket, 0) + 1
        # Frame provenance for the winning outcome, mirroring
        # fold_publisher_rows_into_aggregate (same _FRAME_PROVENANCE_STATUSES
        # gate) so the per-server Generated/Reused/Already-Existed breakdown
        # survives a *completed* retry chain identically to the live run. Slim
        # file_result rows omit frame_source when it's the "extracted" default
        # (``JobManager.record_file_result``), so a published row with no
        # recorded source is treated as extracted.
        if best in _FRAME_PROVENANCE_STATUSES:
            if any(st in {"published_pending_chapters", "published_chapters_failed"} for st in statuses):
                # Chapter-only repair supersedes chapter state, but the BIF
                # was still generated by the earlier successful attempt.
                sources = {
                    fs or ("output_existed" if st == "skipped_output_exists" else "extracted")
                    for st, fs, _, _ in observations
                    if st in _FRAME_PROVENANCE_STATUSES
                }
                best_fs = next((fs for fs in ("extracted", "cache_hit", "output_existed") if fs in sources), "")
            else:
                best_fs = next((fs for st, fs, _, _ in observations if st == best and fs), "")
                if not best_fs and best in ("published", "published_pending_registration"):
                    best_fs = "extracted"
            if best_fs:
                frame_sources = entry.setdefault("frame_sources", {})
                frame_sources[best_fs] = frame_sources.get(best_fs, 0) + 1

    return list(aggregate.values())


def fold_publisher_rows_into_aggregate(aggregate: dict[str, dict], rows: list[dict]) -> None:
    """Fold per-task publisher rows into a per-server count aggregate.

    ``aggregate`` is keyed by ``server_id`` and shaped::

        {server_id: {"server_id": ..., "server_name": ...,
                     "server_type": ..., "counts": {status: count}}}

    plus ``frame_sources`` for preview publishes and ``messages``
    (``{status: shared message or None}``) for the statuses in
    ``_AGGREGATE_MESSAGE_STATUSES``.

    Mutates ``aggregate`` in place. Every dispatch path feeds this one helper so the aggregate stays one
    row per server: appending one row per (file × server) turns a large library scan into an O(N²) write
    storm on the job row.
    """
    for row in rows:
        server_id = row.get("server_id") or ""
        if not server_id:
            continue
        entry = aggregate.get(server_id)
        if entry is None:
            entry = {
                "server_id": server_id,
                "server_name": row.get("server_name") or "",
                "server_type": (row.get("server_type") or "").lower(),
                "counts": {},
            }
            aggregate[server_id] = entry
        else:
            # Late-arriving name/type wins over an empty one — protects
            # against the first row for a server having only the id
            # (e.g. before settings_manager has loaded the display name).
            if not entry.get("server_name") and row.get("server_name"):
                entry["server_name"] = row["server_name"]
            if not entry.get("server_type") and row.get("server_type"):
                entry["server_type"] = row["server_type"].lower()
        status = row.get("status") or "unknown"
        entry["counts"][status] = entry["counts"].get(status, 0) + 1
        if status in CHAPTER_PUBLISHER_STATUSES:
            eligible = entry.setdefault("retryable_counts", {})
            eligible[status] = eligible.get(status, 0) + int(publisher_needs_retry(row))
        chapter_bucket = _chapter_result_bucket(row)
        if chapter_bucket:
            chapter_counts = entry.setdefault("chapter_counts", {})
            chapter_counts[chapter_bucket] = chapter_counts.get(chapter_bucket, 0) + 1
        if status in _AGGREGATE_MESSAGE_STATUSES:
            # None once two rows disagree: there is no single reason to show.
            messages = entry.setdefault("messages", {})
            message = row.get("message") or ""
            if status not in messages:
                messages[status] = message
            elif messages[status] != message:
                messages[status] = None
        # Per-server frame provenance, additive alongside the status counts so
        # existing consumers of ``counts`` are untouched. Lets the Job UI show
        # each server's "Generated (extracted) / Reused (cache_hit) / Already
        # existed (output_existed)" split. Gated on _FRAME_PROVENANCE_STATUSES:
        # a not-indexed / no-owners skip carries a default "extracted" stamp
        # that does NOT mean frames were produced, so it must not be tallied.
        fs = row.get("frame_source")
        if fs and status in _FRAME_PROVENANCE_STATUSES:
            frame_sources = entry.setdefault("frame_sources", {})
            frame_sources[fs] = frame_sources.get(fs, 0) + 1


def _log_webhook_owning_servers(
    config: "Config", server_configs: list["ServerConfig"], owners_per_path: list[list["OwnershipMatch"]]
) -> None:
    """Log a one-line summary of which configured servers own the webhook paths.

    Read top-down, the job log says which servers will be touched and how many paths each owns.

    Args:
        config: The job's Config, for its server pin.
        server_configs: The configured servers.
        owners_per_path: For each webhook path, the servers that own it.
    """
    total = len(owners_per_path)
    if not any(cfg.enabled for cfg in server_configs):
        logger.info("Resolving {} webhook path(s). No servers are set up yet, so ownership isn't checked.", total)
        return

    name_by_id = {cfg.id: (cfg.name or cfg.id) for cfg in server_configs}
    owners_by_server: dict[str, int] = {}
    for owners in owners_per_path:
        for match in owners:
            key = name_by_id.get(match.server_id, match.server_id)
            owners_by_server[key] = owners_by_server.get(key, 0) + 1

    if not owners_by_server:
        logger.info(
            "Resolving {} webhook path(s). None are in an enabled library yet. They are retried in the background.",
            total,
        )
        return

    ordered = ", ".join(f"{name} ({count} path(s))" for name, count in owners_by_server.items())
    pinned = getattr(config, "server_id_filter", None)
    scope_note = f" (pinned to server_id={pinned!r})" if pinned else ""
    unowned = sum(1 for owners in owners_per_path if not owners)
    suffix = f"; {unowned} path(s) unowned" if unowned else ""
    logger.info("Resolving {} webhook path(s) across owning server(s): {}{}{}", total, ordered, scope_note, suffix)


def _enumerate_plex_full_scan_items(
    config: "Config",
    registry: "ServerRegistry",
    *,
    cancel_check: Callable[[], bool] | None = None,
    progress_callback: Callable[..., None] | None = None,
) -> Iterator["ProcessableItem"]:
    """Yield :class:`ProcessableItem` for the Plex full-library scan flow.

    Pulled out as a module-level function so tests can patch this single
    boundary instead of stubbing PlexProcessor + ServerRegistry +
    get_processor_for separately. Production code in ``run_processing``
    invokes this exactly once per Plex full-scan dispatch.
    """
    from ..processing import get_processor_for
    from ..servers.base import ServerType

    # Defence in depth: the gate at
    # :func:`_should_use_multi_server_full_scan` routes 2+ enabled Plex
    # installs to the multi-server path, so reaching this site with more
    # than one enabled Plex would itself be the bug. Filter on ``enabled``
    # here too so a "[disabled Plex-A, enabled Plex-B]" layout doesn't
    # connect to the disabled one when ``media_servers[0]`` happens to be
    # disabled — the user's intent is the enabled server.
    plex_cfg = next((c for c in registry.configs() if c.type is ServerType.PLEX and c.enabled), None)
    if plex_cfg is None:
        return
    plex_processor = get_processor_for(ServerType.PLEX)
    library_ids = list(getattr(config, "plex_library_ids", None) or []) or None
    # Mirror the Emby/Jellyfin multi-server enumerator's "Querying…"
    # banner (see ``_enumerate_items_for_servers``). A full Plex library
    # enumeration on a large TV library can take a while before the
    # first item is yielded via ``list_canonical_paths``; without this
    # the progress bar sits at "0/0" with no message and the job looks
    # frozen. Log at INFO so it
    # lands in the per-job log file too (the UI's Job Detail tab reads
    # from that file, not the progress_callback stream).
    _label = plex_cfg.name or plex_cfg.id or plex_cfg.type.value
    logger.info("Querying {} library… (can take a while for large libraries)", _label)
    if progress_callback is not None:
        try:
            progress_callback(0, 0, f"Querying {_label} library…")
        except Exception as exc:
            logger.debug("progress_callback raised during Plex enumeration banner: {}", exc)
    yield from plex_processor.list_canonical_paths(
        plex_cfg,
        sort_by=getattr(config, "sort_by", None),
        filters=ScanFilters.from_config(config),
        library_ids=library_ids,
        cancel_check=cancel_check,
        progress_callback=progress_callback,
    )


def _dispatch_processable_items(
    items: list,
    *,
    config: "Config",
    registry: "ServerRegistry",
    selected_gpus: list,
    progress_callback: Callable[..., None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    pause_check: Callable[[], bool] | None = None,
    freeze_check: Callable[[], bool] | None = None,
    job_id: str | None = None,
    label: str = "scan",
    server_id_filter: str | None = None,
    worker_callback: Callable[..., None] | None = None,
    on_dispatch_start: Callable[[], None] | None = None,
    worker_pool_callback: Callable[[WorkerPool], None] | None = None,
    priority: int | None = None,
    tracker_wait: Callable[..., None] | None = None,
    carried_state: dict | None = None,
    continuation_context: dict | None = None,
    return_result: bool = False,
    on_item_complete: Callable[[str, str, bool], None] | None = None,
    library_name: str = "",
) -> dict:
    """Submit ``(server_config, ProcessableItem)`` pairs to the shared dispatcher.

    Every trigger (scans, webhooks, continuations) and every vendor feeds the one
    shared :class:`JobDispatcher`, so a scan and an incoming webhook share one
    capped worker pool.

    ``items`` is ``[(server_config, ProcessableItem), ...]``; only the
    ProcessableItem is forwarded — the per-item publish pin is resolved from
    ``config.server_id_filter`` + ``item.server_id`` inside the worker /
    checking stage (:func:`jobs.worker.resolve_per_item_pin`). A file several
    servers list carries no ``item.server_id``, so it publishes to every server
    that owns it.
    ``server_id_filter`` pins the loudness and voice activity follow-ups queued here; publishing reads it from
    ``config``.

    Returns the tracker's per-file ProcessingResult outcome counts
    (``generated`` / ``skipped_bif_exists`` / …) — the same per-item scheme the
    webhook + single-Plex path already produces and every consumer already
    reads.
    """
    import uuid

    from ..web.jobs import PRIORITY_NORMAL
    from .dispatcher import get_dispatcher
    from .group_runtime import initial_pool_sizes

    empty = {r.value: 0 for r in ProcessingResult}
    plain_items = [item for (_server_cfg, item) in items]
    total = len(plain_items)
    if not plain_items:
        if return_result:
            return {"completed": 0, "failed": 0, "failed_paths": [], "total": 0, "cancelled": False, "outcome": empty}
        return empty
    if job_id and not (cancel_check and cancel_check()):
        _queue_loudness_follow_up(job_id, plain_items, server_id_filter)
        _queue_voice_follow_up(job_id, plain_items, server_id_filter)

    # Reuse the shared dispatcher's pool when one already exists (e.g. a
    # concurrent webhook created it); otherwise build one sized from the
    # user's GPU/CPU worker config + selected GPUs.
    existing = get_dispatcher()
    if existing is not None:
        worker_pool = existing.worker_pool
    else:
        sel = list(selected_gpus or [])
        worker_pool = WorkerPool(selected_gpus=sel, **initial_pool_sizes(config, sel))
    dispatcher = get_dispatcher(worker_pool)
    # Another job may have created the dispatcher since the check above; its pool is the one that runs, so it's
    # the one to register (an unused pool registered here would be what Settings saves resize).
    created = existing is None and dispatcher.worker_pool is worker_pool
    worker_pool = dispatcher.worker_pool
    refresh_worker_groups(worker_pool, config, selected_gpus, force=True)
    if created:
        worker_pool.log_created()
    else:
        logger.info("Multi-server {}: using the running worker pool ({})", label, worker_pool.size_summary())

    # Reconcile the (possibly reused/stale) pool to the current GPU config —
    # the same hook the webhook path uses so worker counts track settings.
    if worker_pool_callback:
        try:
            worker_pool_callback(worker_pool)
        except Exception as exc:
            logger.opt(exception=True).warning("Could not set up the workers for the {}: {}", label, exc)

    if on_dispatch_start:
        try:
            on_dispatch_start()
        except Exception as exc:
            logger.opt(exception=True).warning("Could not finish starting the {}: {}", label, exc)

    if progress_callback:
        try:
            carried = sum(int((carried_state or {}).get(key, 0)) for key in ("successful", "failed"))
            progress_callback(carried, total + carried, f"Dispatching {total} item(s)…")
        except Exception as exc:
            logger.debug("progress_callback raised on dispatch banner: {}", exc)

    # A real job always carries a job_id; enumeration helpers occasionally
    # call with None (no Job row). Use a unique synthetic key so two such runs
    # can't collide on the singleton dispatcher's tracker map.
    effective_job_id = job_id or f"{label.replace(' ', '-')}-{uuid.uuid4().hex[:8]}"

    tracker = dispatcher.submit_items(
        job_id=effective_job_id,
        items=plain_items,
        config=config,
        registry=registry,
        title_max_width=200,
        library_name=library_name,
        callbacks={
            "progress_callback": progress_callback,
            "worker_callback": worker_callback,
            "on_item_complete": on_item_complete,
            "cancel_check": cancel_check,
            "pause_check": pause_check,
            "freeze_check": freeze_check,
        },
        priority=priority if priority is not None else PRIORITY_NORMAL,
        carried_state=carried_state,
        # A parked job resumes with the same log prefix.
        continuation_context={**(continuation_context or {}), "library_name": library_name},
    )
    if tracker_wait:
        while not tracker.wait(timeout=0.5):
            tracker_wait(dispatcher, tracker)
    else:
        tracker.wait()
    logger.info("Multi-server {} complete: {} item(s) processed.", label, tracker.completed)
    return tracker.get_result() if return_result else tracker.get_result()["outcome"]


def _one_entry_per_file(listed: list) -> list:
    """A scan's ``(server_config, ProcessableItem)`` list with one entry per file, in first-listed order.

    The entry keeps each server's item id for the file, so publishing skips a lookup. Two cases differ:

    * A file several servers list has no single origin, so it publishes to every server that owns it, as a webhook
      for it would (an origin of Emby or Jellyfin would pin it to that server alone, see ``resolve_per_item_pin``).
    * A file one server lists twice (in two libraries, or a double episode) names none of that server's items:
      each item has its own chapter references and preview flag, and a job that names no item handles every item
      holding the file.
    """
    from ..processing.types import ProcessableItem

    by_path: dict[str, list] = {}
    for server_cfg, item in listed:
        by_path.setdefault(item.canonical_path, []).append((server_cfg, item))
    entries = []
    for path, group in by_path.items():
        if len(group) == 1:
            entries.append(group[0])
            continue
        ids: dict[str, set[str]] = {}
        for _cfg, item in group:
            for server_id, item_id in (item.item_id_by_server or {}).items():
                ids.setdefault(server_id, set()).add(item_id)
        first_cfg, first = group[0]
        origins = {item.server_id for _cfg, item in group}
        entries.append(
            (
                first_cfg,
                ProcessableItem(
                    canonical_path=path,
                    server_id=first.server_id if len(origins) == 1 else "",
                    item_id_by_server={
                        server_id: next(iter(found)) for server_id, found in ids.items() if len(found) == 1
                    },
                    title=next((item.title for _cfg, item in group if item.title), ""),
                    library_id=first.library_id,
                    original_title=next((item.original_title for _cfg, item in group if item.original_title), None),
                ),
            )
        )
    return entries


def _enumerate_items_for_servers(
    candidates: list["ServerConfig"],
    *,
    enumerate_one: Callable[..., Iterator["ProcessableItem"]],
    cancel_check: Callable[[], bool] | None = None,
    label: str,
    progress_callback: Callable[..., None] | None = None,
) -> tuple[list, list[tuple[str, str]]]:
    """Walk every server in ``candidates`` and collect the items each yields.

    Shared by :func:`_run_full_scan_multi_server` and
    :func:`_run_recently_added_multi_server` — both walk the same list of
    candidate :class:`ServerConfig` objects, look up the right
    :class:`VendorProcessor`, and dispatch to *some* enumeration method
    on it. ``enumerate_one(processor, server_cfg) -> Iterator[ProcessableItem]``
    captures the only thing that actually differs between the two callers
    (``processor.list_canonical_paths`` vs ``processor.scan_recently_added``).

    Returns ``(all_items, enumeration_errors)``:
    * ``all_items`` — list of ``(server_config, ProcessableItem)`` ready
      to feed into :func:`_dispatch_processable_items`.
    * ``enumeration_errors`` — list of ``(server_label, "ExcName: msg")``
      tuples, one per server whose enumeration raised. Callers use
      this to distinguish "library was empty" (zero items, no errors —
      green badge fine) from "library couldn't be reached" (zero items
      AND error logged — should surface as a job-level warning so the
      user sees the amber badge instead of a misleading green check).
      Without it, a Jellyfin ``/Items`` timeout skips the library and the
      job reports "completed" with no sign anything went wrong.

    De-duping across servers lives in this helper so it
    applies uniformly to full-scan AND recently-added flows.
    """
    from ..processing import get_processor_for

    all_items: list = []
    enumeration_errors: list[tuple[str, str]] = []

    for server_cfg in candidates:
        try:
            processor = get_processor_for(server_cfg.type)
        except KeyError as exc:
            logger.warning(
                "No processor registered for {!r} ({}). Skipping this server.",
                server_cfg.type,
                exc,
            )
            enumeration_errors.append((server_cfg.name or server_cfg.id or server_cfg.type.value, f"KeyError: {exc}"))
            continue
        if cancel_check and cancel_check():
            logger.info("Cancelled while listing items. Stopping {}.", label)
            return _one_entry_per_file(all_items), enumeration_errors
        # Surface a "Querying…" status BEFORE the per-server walk so the UI
        # progress bar shows the system is alive during the slow library
        # enumeration phase (Emby/Jellyfin TV libraries can take 10–60s
        # before the first item is yielded). Without this, the job sits at
        # "0/0" with no message and users assume it's stuck. Log at INFO
        # so it also lands in the per-job log file (the progress_callback
        # stream is in-memory only — the Job Detail log tab reads the
        # file that the loguru log_sink writes to).
        _server_label = server_cfg.name or server_cfg.id or server_cfg.type.value
        logger.info("Querying {} library… (can take a while for large libraries)", _server_label)
        if progress_callback:
            try:
                progress_callback(0, 0, f"Querying {_server_label} library…")
            except Exception as exc:
                logger.debug("progress_callback raised during enumeration banner: {}", exc)
        try:
            for item in enumerate_one(processor, server_cfg):
                if cancel_check and cancel_check():
                    logger.info("Cancelled while listing items. Stopping {}.", label)
                    return _one_entry_per_file(all_items), enumeration_errors

                all_items.append((server_cfg, item))
        except Exception as exc:
            logger.warning(
                "Couldn't list items on {} server {!r} ({}: {}). Continuing with the next server in scope.",
                server_cfg.type.value,
                server_cfg.name or server_cfg.id,
                type(exc).__name__,
                exc,
            )
            enumeration_errors.append(
                (
                    server_cfg.name or server_cfg.id or server_cfg.type.value,
                    f"{type(exc).__name__}: {exc}",
                )
            )

    return _one_entry_per_file(all_items), enumeration_errors


def _build_multi_server_registry() -> "ServerRegistry | None":
    """Load the live :class:`ServerRegistry` for a multi-server scan/dispatch.

    Wraps the pair of ``settings_manager.get + ServerRegistry.from_settings``
    calls every multi-server entry point repeats and surfaces any failure
    as a warning + ``None`` so callers can ``return zero counts`` early.
    """
    from ..servers import ServerRegistry
    from ..web.settings_manager import get_settings_manager

    try:
        raw_servers = list(get_settings_manager().get("media_servers") or [])
    except Exception as exc:
        logger.warning(
            "Couldn't read the server list for this job ({}: {}). "
            "Open the Servers page and verify at least one enabled server is configured.",
            type(exc).__name__,
            exc,
        )
        return None
    try:
        return ServerRegistry.from_settings(raw_servers)
    except Exception as exc:
        logger.warning(
            "Couldn't load the servers for this job ({}: {}). "
            "Open the Servers page and verify each server has valid auth and a reachable URL.",
            type(exc).__name__,
            exc,
        )
        return None


def _servers_in_scope(
    server_id_filter: str | None, warnings_out: list[str] | None
) -> tuple["ServerRegistry", list["ServerConfig"]] | None:
    """The live registry and the enabled servers a scan covers (just the pinned one when the job has a pin).

    Args:
        server_id_filter: The job's server pin, or None.
        warnings_out: Gets the reason when nothing can be scanned, so the job doesn't end as a plain success.

    Returns:
        ``(registry, servers)``, or None when there is nothing to scan.
    """
    registry = _build_multi_server_registry()
    if registry is None:
        if warnings_out is not None:
            warnings_out.append("Couldn't load the media servers, so nothing was processed. Check the Servers page.")
        return None
    candidates = [
        cfg for cfg in registry.configs() if cfg.enabled and (not server_id_filter or cfg.id == server_id_filter)
    ]
    if not candidates:
        message = "No enabled server matches this job's server choice. Nothing was processed."
        logger.warning(message)
        if warnings_out is not None:
            warnings_out.append(message)
        return None
    return registry, candidates


def _listing_warning(errors: list[tuple[str, str]], *, any_items: bool) -> str:
    """The job warning for servers that couldn't be listed.

    Args:
        errors: ``(server name, error)`` per server that failed.
        any_items: Whether other servers still listed files.

    Returns:
        The warning text.
    """
    names = ", ".join(name for name, _err in errors)
    detail = "; ".join(f"{name}: {msg}" for name, msg in errors)
    consequence = "Their libraries were skipped; other servers added items" if any_items else "No items were processed"
    return (
        f"Couldn't list items on {len(errors)} server(s) ({names}). {consequence}. {detail}. "
        "Run the job again once the server is healthy."
    )


def _run_full_scan_multi_server(
    config: "Config",
    *,
    selected_gpus: list,
    server_id_filter: str | None = None,
    library_ids: list[str] | None = None,
    library_ids_by_server: dict[str, list[str]] | None = None,
    progress_callback: Callable[..., None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    pause_check: Callable[[], bool] | None = None,
    freeze_check: Callable[[], bool] | None = None,
    job_id: str | None = None,
    worker_callback: Callable[..., None] | None = None,
    on_dispatch_start: Callable[[], None] | None = None,
    worker_pool_callback: Callable[[WorkerPool], None] | None = None,
    warnings_out: list[str] | None = None,
    priority: int | None = None,
    tracker_wait: Callable[..., None] | None = None,
    on_item_complete: Callable[[str, str, bool], None] | None = None,
) -> dict:
    """Multi-server full-library scan via the per-vendor :class:`VendorProcessor`.

    Walks every enabled server (or just ``server_id_filter`` when set) using
    the right :class:`VendorProcessor` from the registry, then submits each
    enumerated :class:`ProcessableItem` to the shared :class:`JobDispatcher`,
    whose workers run ``process_canonical_path``. All vendors (Plex, Emby,
    Jellyfin) flow through this one path; ``process_canonical_path`` handles
    publish-to-every-owner fan-out so a Plex+Jellyfin install publishes both
    bundles from a single FFmpeg pass.

    Returns the aggregated ProcessingResult counts keyed by enum value
    (same shape as :func:`_dispatch_processable_items`).

    ``library_ids_by_server`` (server id -> library ids) scopes each server to its own libraries, like the Intro &
    Credits runner; only the servers it names are walked, and a file two of them list is one item published to both.
    ``library_ids`` is the flat list every walked server gets.

    ``warnings_out``: optional list the caller passes in to collect
    user-visible warning strings. The function appends one string per
    server whose enumeration failed AND ended up contributing zero
    items to the scan — these surface in the job UI's amber-badge
    "completed with warning" state via ``complete_job(warning=...)``.
    This out-parameter prevents the silent-green-badge case: a Jellyfin
    ``/Items`` timeout skips the library and the job would otherwise end
    as "completed successfully" with zero items processed.
    """
    counts = {r.value: 0 for r in ProcessingResult}

    scope = _servers_in_scope(server_id_filter, warnings_out)
    if scope is None:
        return counts
    registry, candidates = scope

    if library_ids_by_server:
        if warnings_out is not None:
            walked = {cfg.id for cfg in candidates}
            warnings_out.extend(
                f"Skipped server {sid}: it is disabled or not configured"
                for sid in library_ids_by_server
                if sid not in walked
            )
        candidates = [cfg for cfg in candidates if cfg.id in library_ids_by_server]
        if not candidates:
            message = "None of the servers the scan picked libraries on is enabled. Nothing was processed."
            logger.warning(message)
            if warnings_out is not None:
                warnings_out.append(message)
            return counts

    filters = ScanFilters.from_config(config)
    all_items, enumeration_errors = _enumerate_items_for_servers(
        candidates,
        enumerate_one=lambda processor, server_cfg: processor.list_canonical_paths(
            server_cfg,
            sort_by=getattr(config, "sort_by", None),
            filters=filters,
            library_ids=library_ids_by_server[server_cfg.id] if library_ids_by_server else library_ids,
            cancel_check=cancel_check,
            progress_callback=progress_callback,
        ),
        cancel_check=cancel_check,
        label="full scan",
        progress_callback=progress_callback,
    )

    # Warn even when other servers added items: otherwise the failed server's files are missed with a green badge.
    if warnings_out is not None and enumeration_errors:
        warnings_out.append(_listing_warning(enumeration_errors, any_items=bool(all_items)))

    if not all_items and filters.active and not enumeration_errors:
        logger.info("No items matched the selected full-scan filters across {} server(s)", len(candidates))
        return counts

    if not all_items:
        # A WARNING: the job ends green, and the user would wonder why no previews appeared. Common real causes: a stale library_id (vendor
        # renamed/recreated the library), an auth token scoped away from the
        # library, vendor's background indexer still catching up, or a
        # library type that filters to no Movies/Episodes. Surface it loudly.
        logger.warning(
            "Scanned {} server(s){} and found no items. Check that the libraries still exist "
            "(use Refresh libraries on the Servers page), that the token can see them, that the "
            "server has finished its own scan, and that the libraries hold movies or episodes.",
            len(candidates),
            f" for libraries {', '.join(str(i) for i in library_ids)}" if library_ids else "",
        )
        return counts

    if getattr(config, "sort_by", None) == "random":
        random.Random().shuffle(all_items)
        logger.info("Shuffled {} items for random processing order", len(all_items))

    return _dispatch_processable_items(
        all_items,
        config=config,
        registry=registry,
        selected_gpus=selected_gpus,
        progress_callback=progress_callback,
        cancel_check=cancel_check,
        pause_check=pause_check,
        freeze_check=freeze_check,
        job_id=job_id,
        label="full scan",
        server_id_filter=server_id_filter,
        worker_callback=worker_callback,
        on_dispatch_start=on_dispatch_start,
        worker_pool_callback=worker_pool_callback,
        continuation_context={"warning": " | ".join(warnings_out or [])},
        priority=priority,
        tracker_wait=tracker_wait,
        on_item_complete=on_item_complete,
        library_name="All Libraries",
    )


def _run_recently_added_multi_server(
    config: "Config",
    *,
    selected_gpus: list,
    server_id_filter: str | None = None,
    library_ids: list[str] | None = None,
    lookback_hours: float = 1.0,
    progress_callback: Callable[..., None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    pause_check: Callable[[], bool] | None = None,
    freeze_check: Callable[[], bool] | None = None,
    job_id: str | None = None,
    worker_callback: Callable[..., None] | None = None,
    on_dispatch_start: Callable[[], None] | None = None,
    worker_pool_callback: Callable[[WorkerPool], None] | None = None,
    warnings_out: list[str] | None = None,
    priority: int | None = None,
    tracker_wait: Callable[..., None] | None = None,
    on_item_complete: Callable[[str, str, bool], None] | None = None,
    follow_up_kinds: Collection[str] | None = None,
    make_previews: bool = True,
) -> dict:
    """Recently-added scan for any vendor via :class:`VendorProcessor`.

    Walks every enabled server (or just ``server_id_filter``) calling
    ``processor.scan_recently_added`` for each. Per-vendor processors
    handle the API differences (Plex's ``addedAt>>`` filter vs.
    Emby/Jellyfin's ``DateCreated`` sort) so the orchestrator stays
    vendor-agnostic.

    ``follow_up_kinds`` limits the Intro & Credits / loudness / voice activity jobs queued for the new files (None = all);
    ``make_previews=False`` only lists the files and queues those follow-ups, with no preview dispatch.

    Returns the aggregated ProcessingResult counts. ``warnings_out``
    mirrors :func:`_run_full_scan_multi_server` — without this plumbing
    a Sonarr/Radarr-driven recently-added scan whose Jellyfin /Items
    times out would silently report "completed" with zero items.
    """
    counts = {r.value: 0 for r in ProcessingResult}

    scope = _servers_in_scope(server_id_filter, warnings_out)
    if scope is None:
        return counts
    registry, candidates = scope

    # At least an hour, as ever; not rounded, so a 1.5 h window (or one widened by a wait) keeps its last half hour.
    lookback = max(1.0, float(lookback_hours))
    all_items, enumeration_errors = _enumerate_items_for_servers(
        candidates,
        enumerate_one=lambda processor, server_cfg: processor.scan_recently_added(
            server_cfg,
            lookback_hours=lookback,
            library_ids=library_ids,
        ),
        cancel_check=cancel_check,
        label="recently-added scan",
        progress_callback=progress_callback,
    )

    if warnings_out is not None and enumeration_errors:
        warning = _listing_warning(enumeration_errors, any_items=bool(all_items))
        warnings_out.append(f"Recently added scan: {warning}")

    if not all_items:
        logger.info(
            "Recently added scan checked {} server(s) but found no items in the lookback window ({}h).",
            len(candidates),
            lookback_hours,
        )
        return counts

    if job_id and not (cancel_check and cancel_check()):
        listed = [item for _cfg, item in all_items]
        _remember_item_origins(job_id, listed, config, registry)
        queued_follow_ups = _queue_intro_credits_follow_ups(job_id, listed, server_id_filter, kinds=follow_up_kinds)
    else:
        queued_follow_ups = {}

    if not make_previews:
        queued_names = [
            f"{name} ({len(queued_follow_ups[kind])})" for kind, name in _FOLLOW_UP_NAMES if queued_follow_ups.get(kind)
        ]
        logger.info(
            "Recently added scan found {} new file(s); previews are off, so it only added {}.",
            len(all_items),
            ", ".join(queued_names) if queued_names else "nothing",
        )
        return counts

    return _dispatch_processable_items(
        all_items,
        config=config,
        registry=registry,
        selected_gpus=selected_gpus,
        progress_callback=progress_callback,
        cancel_check=cancel_check,
        pause_check=pause_check,
        freeze_check=freeze_check,
        job_id=job_id,
        label="recently-added scan",
        server_id_filter=server_id_filter,
        worker_callback=worker_callback,
        on_dispatch_start=on_dispatch_start,
        worker_pool_callback=worker_pool_callback,
        continuation_context={"warning": " | ".join(warnings_out or [])},
        priority=priority,
        tracker_wait=tracker_wait,
        on_item_complete=on_item_complete,
        library_name="Recently added",
    )


def _remember_item_origins(job_id: str, items: list, config: "Config", registry: "ServerRegistry") -> None:
    """Keep the item ids of the files an unpinned Recently Added scan publishes to their own server only, in its job.

    ``resolve_per_item_pin`` sends a file listed from Emby or Jellyfin to that server alone. A retry runs its files as
    paths (``_spawn_retry_job``), which only keeps the job's ``webhook_item_id_hints`` for them: with the server the file
    came from first, the retry's item has that server as its origin again (``_run_webhook_paths_phase``), as a vendor
    webhook's does, instead of fanning out to every server. A pinned scan needs none: its retries keep the pin. Never
    raises.

    Args:
        job_id: The Recently Added job.
        items: The files it listed.
        config: Its config.
        registry: Its server registry.
    """
    from .worker import resolve_per_item_pin

    pin = getattr(config, "server_id_filter", None)
    if isinstance(pin, str) and pin:
        return
    hints: dict[str, dict[str, str]] = {}
    for item in items:
        origin = item.server_id
        ids = dict(item.item_id_by_server or {})
        if origin and ids.get(origin) and resolve_per_item_pin(config, item, registry) == origin:
            hints[item.canonical_path] = {origin: ids.pop(origin), **ids}
    if not hints:
        return
    try:
        from ..web.jobs import get_job_manager

        get_job_manager().merge_job_config(job_id, {"webhook_item_id_hints": hints})
    except Exception as exc:
        logger.warning(
            "Couldn't keep which server {} file(s) of Recently added scan {} came from ({}: {}). A retry of them "
            "publishes to every server that has them.",
            len(hints),
            job_id,
            type(exc).__name__,
            exc,
        )


_FOLLOW_UP_NAMES = (
    (JOB_KIND_INTRO_CREDITS, "Intro & Credits"),
    (JOB_KIND_LOUDNESS, "Plex loudness"),
    (JOB_KIND_VOICE, "Plex voice activity"),
)


def _queue_intro_credits_follow_ups(
    job_id: str, items: list, pin: str | None, *, kinds: Collection[str] | None = None
) -> dict[str, list[str]]:
    """Queue the Intro & Credits, loudness and voice activity jobs for a Recently Added scan's files.

    Each names this preview job as its companion and publishes where the file's previews do, as a webhook's jobs do
    (``markers.triggers.submit_follow_ups``); none waits for it.
    Queued before the dispatch, like a webhook's: a job revived after a restart lists its files again, and files a
    waiting follow-up already lists aren't queued twice. Never raises, and one kind failing doesn't skip the others:
    a follow-up problem must not cost the scan its previews.

    Args:
        job_id: The Recently Added preview job.
        items: The files it listed, with the server each came from.
        pin: The scan's server pin (``server_id_filter``); None when unpinned.
        kinds: Which follow-ups to queue (``JOB_KIND_INTRO_CREDITS`` / ``JOB_KIND_LOUDNESS`` / ``JOB_KIND_VOICE``); None = all.

    Returns:
        The ids of the jobs queued or joined, by kind; a kind that queued nothing is absent.
    """
    from ..markers.job_runner import RECENTLY_ADDED_SOURCE
    from ..markers.triggers import submit_follow_ups

    submit = {
        JOB_KIND_INTRO_CREDITS: lambda: submit_follow_ups(
            preview_job_id=job_id, items=list(items), source=RECENTLY_ADDED_SOURCE, pin=pin
        ),
        JOB_KIND_LOUDNESS: lambda: _queue_loudness_follow_up(job_id, items, pin, source=RECENTLY_ADDED_SOURCE),
        JOB_KIND_VOICE: lambda: _queue_voice_follow_up(job_id, items, pin, source=RECENTLY_ADDED_SOURCE),
    }
    queued: dict[str, list[str]] = {}
    for kind, name in _FOLLOW_UP_NAMES:
        if kinds is not None and kind not in kinds:
            continue
        try:
            queued[kind] = submit[kind]()
        except Exception:
            logger.exception("Could not queue the {} jobs for the files Recently added scan {} listed", name, job_id)
    return queued


def _queue_loudness_follow_up(
    job_id: str,
    items: list,
    pin: str | None,
    *,
    source: str | None = None,
) -> list[str]:
    """Queue opted-in loudness for this preview's enumerated files, without another library scan.

    See :func:`_queue_audio_follow_up`.
    """
    from ..markers.triggers import _submit_loudness_follow_up

    return _queue_audio_follow_up(_submit_loudness_follow_up, JOB_KIND_LOUDNESS, job_id, items, pin, source)


def _queue_voice_follow_up(
    job_id: str,
    items: list,
    pin: str | None,
    *,
    source: str | None = None,
) -> list[str]:
    """Queue opted-in voice activity for this preview's enumerated files, without another library scan.

    See :func:`_queue_audio_follow_up`.
    """
    from ..markers.triggers import _submit_voice_follow_up

    return _queue_audio_follow_up(_submit_voice_follow_up, JOB_KIND_VOICE, job_id, items, pin, source)


def _queue_audio_follow_up(
    submit: Callable[..., list[str]],
    kind: str,
    job_id: str,
    items: list,
    pin: str | None,
    source: str | None,
) -> list[str]:
    """Queue a loudness or voice activity job for this preview's enumerated files.

    Manual and retry runs never spawn new feature jobs, and a webhook's preview job doesn't either: the webhook queued
    its job when it arrived. ``follows_job_id`` identifies this preview's own follow-ups across restart,
    deduplicating its upfront Recently Added follow-up at dispatch time. A preview job saved with
    ``follow_up_kinds`` (a schedule's ticked job types) queues only those; without the key, every kind.

    Returns:
        The id of the job queued, as a list; empty when none was.
    """
    try:
        from ..job_kinds import JOB_KIND_PREVIEWS
        from ..web.jobs import get_job_manager

        preview = get_job_manager().get_job(job_id)
        if preview is None or preview.kind != JOB_KIND_PREVIEWS:
            return []
        cfg = preview.config or {}
        if cfg.get("is_retry") or cfg.get("is_retry_attempt") or cfg.get("retry_attempt"):
            return []
        ticked = cfg.get("follow_up_kinds")
        if ticked is not None and kind not in ticked:
            return []
        if cfg.get("webhook_paths"):
            # The webhook queued its own job when it arrived (``markers.triggers.submit_webhook_jobs``).
            return []
        origin = source or str(cfg.get("source") or "manual")
        if origin == "manual":
            # A manual run does exactly what its dialog ticked; each feature is its own job there.
            return []
        return submit(job_id, [item.canonical_path for item in items], origin, pin)
    except Exception:
        name = dict(_FOLLOW_UP_NAMES)[kind]
        logger.exception("Could not queue the {} job for the files preview job {} listed", name, job_id)
        return []


def _should_use_multi_server_full_scan(config: "Config") -> bool:
    """Decide whether the full-library scan should go through the multi-server path.

    Use the multi-server scan when ANY of the following holds (and there are
    no webhook paths — the webhook flow has its own selector):

    * The job picked libraries on several servers (``library_ids_by_server``).
    * The job is pinned to anything but an enabled Plex server.
    * No Plex configured at all.
    * At least one non-Plex server (Emby / Jellyfin) is enabled.
    * Two or more enabled Plex servers are configured.

    The single-Plex branch only fires for the pure single-Plex install.
    It enumerates exactly one Plex config (the first enabled match from
    ``registry.configs()``) and has no notion of ``server_id_filter`` —
    so on a 2-Plex install pinning to the second Plex would still scan
    the first, silently.
    """
    if getattr(config, "webhook_paths", None):
        return False
    if getattr(config, "library_ids_by_server", None):
        # Only this path scopes each server to its own libraries; the Plex-only path would scan every Plex library.
        return True
    from ..web.settings_manager import get_settings_manager

    servers = [e for e in get_settings_manager().get("media_servers") or [] if isinstance(e, dict)]
    enabled = [(e.get("id"), (e.get("type") or "").lower()) for e in servers if e.get("enabled", True)]
    enabled_plex_ids = [server_id for server_id, server_type in enabled if server_type == "plex"]
    pin = getattr(config, "server_id_filter", None)
    pinned_elsewhere = bool(servers) and isinstance(pin, str) and bool(pin) and pin not in enabled_plex_ids
    has_non_plex_server = any(server_type in ("emby", "jellyfin") for _id, server_type in enabled)
    no_plex_at_all = not (config.plex_url and config.plex_token)
    return pinned_elsewhere or no_plex_at_all or has_non_plex_server or len(enabled_plex_ids) >= 2


# The outcome counters that mean a file's preview is in place (made now, or already there). ``published`` and
# ``skipped_output_exists`` are counted for tallies that carry publisher statuses.
SUCCESS_OUTCOME_KEYS = ("generated", "published", "skipped_output_exists", "skipped_bif_exists")


def count_successes(outcome: dict | None) -> int:
    """How many files of an outcome tally ended with their preview in place."""
    return sum((outcome or {}).get(key, 0) for key in SUCCESS_OUTCOME_KEYS)


def _maybe_log_path_mapping_misconfig(aggregate_outcome: dict, processed: int, mode: str | None = None) -> bool:
    """Emit the path-mapping misconfiguration warning when the run looks broken.

    Returns ``True`` when the warning fired so callers and tests can assert on
    the exact predicate (files finished as ``skipped_file_not_found`` and no
    file ended with its preview in place, see :func:`count_successes`). Splitting this
    out lets the rule be unit-tested without exercising the entire
    ``run_processing`` pipeline.

    A webhook run names its files, and a file deleted since is as likely as a wrong mapping, so it gets no mapping
    advice (``mode == "webhook_paths"``).
    """
    not_found = aggregate_outcome.get("skipped_file_not_found", 0)
    if processed > 0 and not_found > 0 and count_successes(aggregate_outcome) == 0:
        if mode == "webhook_paths":
            logger.warning(
                "None of the {} item(s) were found on disk, so no previews were made. "
                "See each file's reason in the Files panel.",
                not_found,
            )
            return True
        logger.warning(
            "None of the {} item(s) were found on disk, so no previews were made. The server reports each file at "
            "a path this app can't see. Add a row on the server's Path mappings tab that turns the server's path "
            "into this app's path.",
            not_found,
        )
        return True
    return False


def _format_outcome_summary(aggregate_outcome: dict) -> str:
    """Build the one-line "X generated, Y already existed, Z failed" string for the end-of-job log.

    Pure formatter — only counts that fired appear in the output, in a stable
    order. Returns the literal string ``"no items processed"`` when every
    counter is zero so the log line is never empty.
    """
    parts = []
    counters = (
        ("generated", "{n} generated"),
        ("skipped_bif_exists", "{n} already existed"),
        ("skipped_not_indexed", "{n} not indexed yet"),
        ("skipped_file_not_found", "{n} not found"),
        ("skipped_source_gone", "{n} gone from disk"),
        ("skipped_excluded", "{n} excluded"),
        ("skipped_invalid_hash", "{n} invalid hash"),
        ("failed", "{n} failed"),
        ("no_media_parts", "{n} no media parts"),
    )
    for key, template in counters:
        n = aggregate_outcome.get(key, 0)
        if n:
            parts.append(template.format(n=n))
    return ", ".join(parts) if parts else "no items processed"


def _build_path_mapping_mismatch_hints(unresolved_paths: list[str], server_configs: list) -> dict[str, str]:
    """Detect likely path-mapping mismatches and return per-path hints.

    Returns a dict keyed by the originating path so each unresolved row
    picks its own hint.

    For each unresolved webhook path, walks every configured server's
    library remote_paths and looks for a location that's a
    path-boundary substring of the webhook path — the fingerprint of
    "Sonarr/Radarr is reporting one prefix but the server stores
    another." When found, the dict entry contains a hint string the
    file_result row can show in place of the generic "Not found"
    message. When no library location is a substring of the path at all
    (the sender's mount root differs entirely), the path
    still gets a generic fallback hint naming the received root and the
    "Path on Apps (Sonarr, Radarr, Webhooks)" field, so every unresolved path is keyed in
    the returned dict (none are left for the caller to handle generically).
    The only way a path is absent is if there are no configured library
    locations at all, in which case the function returns ``{}`` early.
    """
    if not unresolved_paths or not server_configs:
        return {}

    from ..plex_client import _mismatch_covered_by_mappings

    locations: list[str] = []
    location_owners: dict[str, list[tuple[str, list[dict]]]] = {}
    for cfg in server_configs:
        if not getattr(cfg, "enabled", True):
            continue
        for lib in cfg.libraries or []:
            if not getattr(lib, "enabled", True):
                continue
            for loc in lib.remote_paths or ():
                if not str(loc).strip():
                    continue
                norm_loc = str(loc).rstrip("/")
                locations.append(norm_loc)
                location_owners.setdefault(norm_loc, []).append((cfg.name or cfg.id, list(cfg.path_mappings or [])))

    if not locations:
        return {}

    # Longest-first so more-specific library locations match before
    # broader ones (e.g. /media/tv before /media so the hint suggests
    # the closer parent).
    norm_locations = sorted({loc for loc in locations}, key=len, reverse=True)
    all_mappings = [mappings for owners_list in location_owners.values() for _, mappings in owners_list]

    hints: dict[str, str] = {}
    for upath in unresolved_paths:
        upath_norm = upath.replace("\\", "/")
        upath_lower = upath_norm.lower()
        for server_loc in norm_locations:
            loc_lower = server_loc.lower()
            idx = upath_lower.find(loc_lower)
            if idx <= 0:
                continue
            # Path-boundary check — /media/tv must not match /media/tv2.
            end_idx = idx + len(loc_lower)
            if end_idx < len(upath_lower) and upath_lower[end_idx] != "/":
                continue

            extra = upath_norm[:idx]
            # Suggest the parent so the mapping covers sibling
            # libraries (e.g. /media covers both /media/tv and
            # /media/movies).
            server_parent = os.path.dirname(server_loc)
            if server_parent and server_parent != "/":
                server_pfx = server_parent
                webhook_pfx = extra.rstrip("/") + server_parent
            else:
                server_pfx = server_loc
                webhook_pfx = extra.rstrip("/") + server_loc

            # Coverage check: is there already a mapping that would
            # have bridged this prefix gap on the owning server?
            candidate_owners: list[tuple[str, list[dict]]] = []
            for loc, owners_list in location_owners.items():
                if loc == server_pfx or loc.startswith(server_pfx.rstrip("/") + "/"):
                    candidate_owners.extend(owners_list)
            owner_covers = any(
                _mismatch_covered_by_mappings(webhook_pfx, server_pfx, mappings) for _, mappings in candidate_owners
            )
            if owner_covers:
                hints[upath] = (
                    f"Path mapping '{webhook_pfx}' → '{server_pfx}' is configured but file not "
                    "found (may not be indexed yet)"
                )
                break

            other_covers = any(_mismatch_covered_by_mappings(webhook_pfx, server_pfx, m) for m in all_mappings)
            if other_covers:
                hints[upath] = (
                    f"Path mapping '{webhook_pfx}' → '{server_pfx}' is configured on a different "
                    "server but the owning server is missing it. Add the mapping on that server's "
                    "Path mappings tab too."
                )
            else:
                hints[upath] = (
                    f"Possible prefix mismatch: webhook sends '{webhook_pfx}' but a configured "
                    f"library uses '{server_pfx}'. Add a row on the server's Path mappings tab: server path = "
                    f"{server_pfx}, webhook path = {webhook_pfx}"
                )
            break

        if upath not in hints:
            # No configured library location appears anywhere in this webhook
            # path, so the substring-pivot above found nothing — the sender's
            # mount root differs entirely from every server's view (the classic
            # Sonarr/Radarr-on-a-different-mount case, where neither
            # the media-server's remote prefix nor this app's local prefix is a
            # prefix of the incoming path). We can't derive the exact split, but
            # we CAN name the root the webhook arrived with and point the
            # operator straight at the field that fixes it — far more useful
            # than a bare "Not found".
            upath_norm = upath.replace("\\", "/")
            segments = [s for s in upath_norm.split("/") if s]
            webhook_root = "/" + segments[0] if segments else upath_norm
            example_loc = norm_locations[-1]
            owner_name = location_owners.get(example_loc, [("your server", [])])[0][0]
            hints[upath] = (
                f"Webhook sent '{upath_norm}' but no configured library matches it. "
                f"If this came from Sonarr/Radarr/Tdarr, they see your media at a different path "
                f"than {owner_name} reports (e.g. '{example_loc}'). Add the webhook's path root "
                f"(e.g. '{webhook_root}') in the 'Path on Apps (Sonarr, Radarr, Webhooks)' column on "
                f"{owner_name}'s Path mappings tab."
            )

    return hints


def split_node_failures(
    failed_paths: list[str], node_failures: dict[str, str], input_by_canonical: dict[str, str]
) -> tuple[list[str], dict[str, str]]:
    """Split a dispatch's failed files into the ones whose processing failed and the ones a node couldn't run.

    Every dispatched file was found and owned, so neither kind is "not found on any server": the node-failed ones are
    worded with why their node couldn't run them, the others keep the failed row their worker wrote.

    Args:
        failed_paths: The dispatch's failed files (canonical paths).
        node_failures: Canonical path -> why its node couldn't run it.
        input_by_canonical: Canonical path -> the path the webhook sent.

    Returns:
        The other failed files and the node-failed ones (path -> why), both keyed by the path the webhook sent.
    """
    others = [input_by_canonical.get(path, path) for path in failed_paths if path not in node_failures]
    node_failed = {input_by_canonical.get(path, path): why for path, why in node_failures.items()}
    return others, node_failed


def _classify_processing_mode(config: "Config") -> str:
    """Decide which processing phase ``run_processing`` should execute.

    Returns one of:

    * ``"webhook_paths"`` — the job has a concrete path list; dispatch via
      :func:`_run_webhook_paths_phase`.
    * ``"refuse_malformed_webhook"`` — the job is webhook-origin
      (``webhook_source`` set) but ``webhook_paths`` is empty / None.
      The caller MUST NOT fall through to a full library scan: doing so
      attributes a 100k+ item scan to a Job that the UI presents as a
      single-file webhook entry (for example after a restart revived a webhook job
      whose ``webhook_paths`` were not persisted in ``job.config``). The webhook-side
      persistence closes the primary hole;
      this branch is defense in depth against any future code path that
      ships a webhook job without paths.
    * ``"recently_added"`` — a scheduled "Recently added" scan
      (``config.recently_added_since`` set): list each server's
      new items and dispatch them (:func:`_run_recently_added_multi_server`).
      Its source (``scheduled_recently_added``) is not a webhook's, so it
      isn't refused; a retry of it carries ``webhook_paths`` and runs those.
    * ``"full_scan"`` — no webhook markers at all; legitimate scheduled
      or manual full-library scan.

    Pure function; only reads attributes on ``config``. Tested in
    ``tests/test_orchestrator_webhook_fallthrough.py``.
    """
    if getattr(config, "webhook_paths", None):
        return "webhook_paths"
    if isinstance(getattr(config, "recently_added_since", None), datetime):
        return "recently_added"
    if getattr(config, "webhook_source", None):
        return "refuse_malformed_webhook"
    return "full_scan"


def _other_local_forms(path: str, canonical_path: str, server_configs: list["ServerConfig"]) -> list[str]:
    """The other on-disk forms of a webhook path, for owners whose libraries don't cover ``canonical_path``.

    Publishing matches a server's own library folders only, so two servers that see one file under different local
    mounts each need their own form of it.

    Args:
        path: The path as the webhook sent it.
        canonical_path: The form already being dispatched.
        server_configs: The configured servers.

    Returns:
        One existing file per group of servers not yet covered; empty when one form reaches every owner. A form that
        isn't on disk is left out, so a server's second disk mapping never adds a file.
    """
    if len(server_configs) < 2:
        return []
    covered = {match.server_id for match in find_owning_servers(canonical_path, server_configs)}
    forms: list[str] = []
    for candidate in webhook_path_candidates(path, server_configs):
        owners = {match.server_id for match in find_owning_servers(candidate, server_configs)}
        if owners - covered and _exists(candidate):
            forms.append(candidate)
            covered |= owners
    return forms


def _run_webhook_paths_phase(
    config: "Config",
    registry: "ServerRegistry",
    *,
    dispatch_items: Callable[[list, str], dict],
    progress_callback: Callable[..., None] | None,
    cancel_check: Callable[[], bool] | None,
    job_id: str | None,
    totals: dict,
    aggregate_outcome: dict,
    continuation_context: dict | None = None,
) -> dict:
    """Dispatch every webhook path through the unified peer-equal fan-out.

    Mutates ``totals`` (keys: ``processed``, ``successful``, ``failed``,
    ``cancelled``) and ``aggregate_outcome`` in place so the caller can
    keep accumulating across phases. Returns the ``webhook_resolution``
    dict that becomes part of the job's return_data.

    Architecture: every webhook path is a :class:`ProcessableItem` and
    runs through ``dispatch_items`` → ``process_canonical_path``. That
    worker handles per-server ownership resolution + parallel fan-out
    so Plex, Emby, and Jellyfin all publish for any path they own.
    There is no Plex-first stage and no fallback: every server
    is a peer. Paths owned by no enabled server fast-skip here so a
    worker thread never gets handed a path it can't process.

    Vendor-webhook hints (Plex/Emby/Jellyfin native plugins that
    already named the item id) flow through unchanged via
    ``ProcessableItem.item_id_by_server`` so the relevant adapter
    skips a slow reverse-lookup. The dispatcher's lazy
    ``_make_item_id_resolver`` handles the no-hint case per-server.

    A file that owning servers see under different local paths is dispatched once per path
    (:func:`_other_local_forms`); a pinned one only as the pinned server sees it.
    """
    from ..plex_client import _expand_directory_to_media_files
    from ..processing.types import ProcessableItem as _PI
    from .worker import resolve_per_item_pin

    raw_paths = list(config.webhook_paths or [])
    if not raw_paths:
        return {
            "unresolved_paths": [],
            "skipped_paths": [],
            "resolved_count": 0,
            "total_paths": 0,
            "path_hints": [],
        }

    server_configs = list(registry.configs())

    # A manual trigger or webhook can hand us a *folder*
    # (a TV series root, a season directory) instead of a single file.
    # The unified dispatcher works one video file at a time, so expand
    # any directory into the video files it contains before resolving
    # owners. Without it, folder submissions hit the os.path.isfile
    # gate in process_canonical_path and are mis-reported as
    # "missing on disk" then retried forever. We pool
    # path_mappings from every enabled server so a folder that only
    # exists under a mapped local prefix still resolves to disk.
    #
    # Hint-keying invariant: webhook_item_id_hints (read below) is keyed
    # by the raw webhook path. Vendor webhooks always emit a single FILE
    # path, which passes through expansion unchanged so its hint key
    # survives; only Manual Generation submits folders, and those carry
    # no hints. So expanded file paths intentionally have no hint — this
    # never strips a real one.
    all_mappings: list[dict] = []
    for cfg in server_configs:
        all_mappings.extend(getattr(cfg, "path_mappings", None) or [])
    paths = _expand_directory_to_media_files(raw_paths, all_mappings, cancel_check=cancel_check)
    # A walk cut short by a cancel holds only part of the folders: resolving those would run a cancelled job.
    if cancel_check and cancel_check():
        totals["cancelled"] = True
        return {
            "unresolved_paths": [],
            "skipped_paths": [],
            "resolved_count": 0,
            "total_paths": 0,
            "path_hints": [],
        }
    total_paths = len(paths)

    if progress_callback:
        progress_callback(0, total_paths, f"Resolving {total_paths} webhook path(s) across configured servers…")
    owners_per_path: list[list] = []

    hints = getattr(config, "webhook_item_id_hints", None) or {}

    webhook_items: list[_PI] = []
    # Keep a parallel canonical→raw-input map so the retried
    # ``unresolved_paths`` and ``failed_paths`` lists (consumed by
    # job_runner.py for file_result rows + retry hint lookup keying) stay
    # in a SINGLE namespace (the raw webhook input) whether a path was a
    # no_owner skip or a FAILED dispatch outcome.
    # Without this, no_owner paths landed in unresolved_paths as raw
    # webhook strings while FAILED paths landed as server-view
    # canonical strings → the retry job's
    # ``webhook_item_id_hints`` lookup (keyed by raw input) missed
    # FAILED items entirely → retries paid the slow Jellyfin Pass 2
    # cost instead of using the hint short-circuit.
    canonical_to_input: dict[str, str] = {}
    no_owners: list[str] = []
    for path in paths:
        # Resolve the webhook-source path to a server-view canonical
        # path AND its owners in one pass. Sonarr/Radarr emit paths in
        # their own namespace (``/data/TV Shows/...``) and the server
        # libraries report a different one (``/disk/TV Shows``);
        # the helper translates via webhook_prefixes and returns the
        # canonical form that matches the library, so the downstream
        # ``process_canonical_path._resolve_owners`` lookup (which
        # doesn't translate) gets a path it can match. Without this
        # the worker picks up the path, the per-server check fails,
        # and the job lands NO_OWNERS milliseconds later despite
        # multiple servers actually owning the file.
        canonical_path, owners = _resolve_webhook_path_to_canonical(path, server_configs)
        owners_per_path.append(owners)
        per_path = hints.get(path) or {}
        if not owners:
            # When no library covers the path BUT the
            # webhook payload supplied a vendor item-id hint (Plex
            # ``library.new``, Emby ``ItemAdded``, Jellyfin plugin
            # webhook all do), the dispatcher's ``_resolve_publishers``
            # would still honour the hint via the hinted server's
            # adapter. The orchestrator gate previously fast-skipped
            # this case → user adds a library, gets a webhook before
            # our cache refreshes, the very webhook that should
            # bootstrap the new library silently does nothing.
            #
            # Library-cache staleness during library-add → first
            # webhook silently dropped. Honour the hint: dispatch the
            # path with the hinted server pinned via item.server_id;
            # downstream resolver looks up the hinted server's id and
            # fans out only there.
            if not per_path:
                no_owners.append(path)
                continue
            logger.debug(
                "Webhook path {} has no library coverage but vendor hint(s) supplied "
                "{!r}. Using the hint and dispatching anyway (the library list may be "
                "stale after a library was added).",
                path,
                list(per_path.keys()),
            )
        # Hint dicts always have one entry today (vendor webhooks carry
        # exactly one server hint); a future caller passing multiple
        # gets dict-insertion order with a debug line so it's traceable.
        if len(per_path) > 1:
            logger.debug(
                "ProcessableItem for {} has {} hint server(s); using first ({}). "
                "Other hints still flow into item_id_by_server.",
                path,
                len(per_path),
                next(iter(per_path)),
            )
        server_id = next(iter(per_path), "")

        def _item(form: str, origin: str, ids: dict) -> _PI:
            return _PI(
                canonical_path=form,
                server_id=origin,
                item_id_by_server=ids,
                title=os.path.basename(form.rstrip("/")) or form,
                library_id=None,
            )

        item = _item(canonical_path, server_id, dict(per_path))
        pin = resolve_per_item_pin(config, item, registry)
        extra_items: list[_PI] = []
        if isinstance(pin, str):
            # Only the pinned server publishes, so dispatch the form its own libraries hold.
            pinned = [cfg for cfg in server_configs if cfg.id == pin]
            pinned_path, pinned_owners = _resolve_webhook_path_to_canonical(path, pinned, log_resolution=False)
            if pinned_owners and pin not in {m.server_id for m in find_owning_servers(canonical_path, server_configs)}:
                item = _item(pinned_path, server_id, dict(per_path))
        elif owners:
            for form in _other_local_forms(path, canonical_path, server_configs):
                # A hint naming a server that doesn't hold this form would publish it there a second time.
                holders = {m.server_id for m in find_owning_servers(form, server_configs)}
                ids = {sid: item_id for sid, item_id in per_path.items() if sid in holders}
                logger.info(
                    "Webhook path {!r} is also at {!r} for another server, so it is processed there too.", path, form
                )
                extra_items.append(_item(form, server_id if server_id in ids else "", ids))
        for dispatched in (item, *extra_items):
            webhook_items.append(dispatched)
            # Track canonical → raw input so a FAILED outcome can be
            # surfaced under the original webhook path.
            canonical_to_input[dispatched.canonical_path] = path

    _log_webhook_owning_servers(config, server_configs, owners_per_path)

    unresolved: list[str] = list(no_owners)
    failed_inputs: list[str] = []
    node_failed: dict[str, str] = {}
    # Path-keyed mismatch hints. Built per-path so a
    # multi-path webhook with N different mismatches displays N
    # different hints — one per file_result row, not one borrowed
    # from slot 0.
    path_hint_map: dict[str, str] = {}

    if no_owners:
        logger.info(
            "{} webhook path(s) aren't in any enabled library. They are retried in the background. "
            "If they keep failing, check each server's Path mappings tab.",
            len(no_owners),
        )
        # When a path is unowned but a configured library's location is
        # a path-boundary substring of the webhook path, the user almost
        # certainly has a path-mapping mismatch (Sonarr/Radarr send
        # ``/data/Movies/X.mkv`` but Plex/Emby/Jellyfin reports
        # ``/media/Movies/X.mkv``, no mapping configured). Surfacing
        # this hint per-row tells the user *why* instead of a bare "Not
        # found".
        path_hint_map.update(_build_path_mapping_mismatch_hints(no_owners, server_configs))

    if webhook_items:
        if continuation_context is not None:
            continuation_context["webhook_resolution"] = {
                "unresolved_paths": list(unresolved),
                "skipped_paths": [],
                "total_paths": total_paths,
                "input_by_canonical": dict(canonical_to_input),
                "path_hint_map": dict(path_hint_map),
                "path_hints": list(dict.fromkeys(path_hint_map.values())),
            }
        result = dispatch_items(webhook_items, "Webhook Targets")
        totals["successful"] += result["completed"]
        totals["failed"] += result["failed"]
        totals["processed"] += result["completed"] + result["failed"]
        totals["cancelled"] = totals["cancelled"] or result["cancelled"]
        for k, v in (result.get("outcome") or {}).items():
            aggregate_outcome[k] = aggregate_outcome.get(k, 0) + v
        # A FAILED file was found and owned (an unowned one ends NO_OWNERS, never FAILED), so it isn't unresolved
        # and gets no path-mapping hint: its row keeps the failure its worker wrote. Raw webhook-input paths, so the
        # retry job's ``webhook_item_id_hints`` lookup (keyed by raw input) still finds its hint.
        failed_inputs, node_failed = split_node_failures(
            result.get("failed_paths") or [], result.get("node_failures") or {}, canonical_to_input
        )
        # A file dispatched under two local paths is still one webhook path.
        failed_inputs = list(dict.fromkeys(failed_inputs))

    return {
        "unresolved_paths": unresolved,
        "failed_paths": failed_inputs,
        "node_failed": node_failed,
        "skipped_paths": [],
        "resolved_count": total_paths - len(unresolved),
        "total_paths": total_paths,
        # ``path_hints`` is the flat, de-duplicated hint list; ``path_hint_map``
        # carries the per-path correspondence.
        "path_hints": list(dict.fromkeys(path_hint_map.values())),
        "path_hint_map": dict(path_hint_map),
        # File rows are keyed by the dispatched (canonical) path; job_runner's retry needs the path the webhook
        # sent for a file that wasn't on disk, so it can resubmit that file alone.
        "input_by_canonical": dict(canonical_to_input),
    }


def _run_plex_full_scan_phase(
    config: "Config",
    registry: "ServerRegistry",
    *,
    dispatch_items: Callable[[list, str], dict],
    progress_callback: Callable[..., None] | None,
    cancel_check: Callable[[], bool] | None,
    totals: dict,
    aggregate_outcome: dict,
    work_context: dict,
) -> bool:
    """Enumerate the full Plex library and dispatch every item.

    Mutates ``totals`` (keys: ``processed``, ``successful``, ``failed``,
    ``cancelled``) and ``aggregate_outcome`` in place. A library that couldn't be listed puts the job warning in
    ``work_context["warning"]``, and the files that were listed are still dispatched. Returns ``True`` if
    enumeration completed (even if no items were found); ``False`` if the
    enumeration itself raised — the caller should treat that as a fatal
    job error.

    The dispatch goes through the same unified per-vendor processor →
    ProcessableItem → process_canonical_path path that Emby and Jellyfin
    use, so per-item logs mention the per-vendor adapter.
    """
    all_media_items: list = []
    try:
        for item in _enumerate_plex_full_scan_items(
            config,
            registry,
            cancel_check=cancel_check,
            progress_callback=progress_callback,
        ):
            if cancel_check and cancel_check():
                totals["cancelled"] = True
                break
            all_media_items.append(item)
    except LibrariesNotListedError as exc:
        work_context["warning"] = (
            f"Couldn't list all of the Plex libraries: {exc}. Files that weren't listed were skipped. "
            "Run the job again once the server is healthy."
        )
        logger.warning(work_context["warning"])
    except Exception:
        logger.exception(
            "Couldn't list the Plex libraries. Check that Plex is reachable and that the token on the server's "
            "Connection tab is valid."
        )
        return False

    if cancel_check and cancel_check():
        logger.info("Cancelled before any file started. Nothing was processed.")
        totals["cancelled"] = True
        return True

    if not all_media_items:
        logger.info("No matching media items found across selected libraries")
        return True
    all_media_items = [item for _cfg, item in _one_entry_per_file([(None, item) for item in all_media_items])]

    # When sort_by is "random", shuffle the combined cross-library list so
    # parallel workers statistically pull from multiple physical disks at
    # once (big win on unraid shfs / mergerfs / JBOD setups).
    if config.sort_by == "random":
        random.Random().shuffle(all_media_items)
        logger.info("Shuffled {} items for random processing order", len(all_media_items))

    total_items = len(all_media_items)
    logger.info("Processing {} items across selected Plex libraries", total_items)

    result = dispatch_items(all_media_items, "All Libraries")
    totals["successful"] += result["completed"]
    totals["failed"] += result["failed"]
    totals["processed"] += result["completed"] + result["failed"]
    totals["cancelled"] = totals["cancelled"] or result["cancelled"]
    outcome = result.get("outcome") or {}
    for k, v in outcome.items():
        aggregate_outcome[k] = aggregate_outcome.get(k, 0) + v
    return True


def run_processing(
    config: "Config",
    selected_gpus: list,
    progress_callback: Callable[..., None] | None = None,
    worker_callback: Callable[..., None] | None = None,
    item_complete_callback: Callable[[str, str, bool], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    pause_check: Callable[[], bool] | None = None,
    freeze_check: Callable[[], bool] | None = None,
    worker_pool_callback: Callable[[WorkerPool], None] | None = None,
    job_id: str | None = None,
    on_dispatch_start: Callable[[], None] | None = None,
    priority: int | None = None,
    tracker_wait: Callable[..., None] | None = None,
    continuation: dict | None = None,
) -> dict | None:
    """Run the main processing workflow.

    Args:
        config: Configuration object.
        selected_gpus: List of (gpu_type, gpu_device, gpu_info) tuples
            for enabled GPUs.
        progress_callback: Optional callback(current, total, message)
            for progress updates.
        worker_callback: Optional callback(workers_list) for worker
            status updates.
        item_complete_callback: Optional callback(display_name, title,
            success) when a worker finishes an item.
        cancel_check: Optional callable returning True when processing
            should stop.
        pause_check: Optional callable returning True when processing
            should pause dispatch.
        freeze_check: Optional callable returning True while running files' ffmpeg must stop where it is.
            Defaults to ``pause_check``.
        worker_pool_callback: Optional callable receiving WorkerPool on
            create/cleanup.
        job_id: Optional job identifier for multi-job dispatch.
        on_dispatch_start: Optional callable invoked once before the
            first batch of items is dispatched.
        priority: Optional dispatch priority (1=high, 2=normal, 3=low).

    Returns:
        Dict with outcome counts and optional webhook resolution info,
        or None on fatal error.

    """
    return_data: dict = {}
    work_context: dict = {}
    # What every dispatch of this job gets, so no path can leave one out.
    hooks: dict[str, Any] = {
        "progress_callback": progress_callback,
        "worker_callback": worker_callback,
        "on_item_complete": item_complete_callback,
        "cancel_check": cancel_check,
        "pause_check": pause_check,
        "freeze_check": freeze_check,
        "job_id": job_id,
        "on_dispatch_start": on_dispatch_start,
        "worker_pool_callback": worker_pool_callback,
        "priority": priority,
        "tracker_wait": tracker_wait,
    }
    try:
        if continuation is not None:
            registry = _build_multi_server_registry()
            if registry is None:
                raise RuntimeError("Could not restore media server configuration")
            context = continuation.get("context") or {}
            resumed = _dispatch_processable_items(
                [(None, item) for item in checkpoint_items(continuation)],
                config=config,
                registry=registry,
                selected_gpus=selected_gpus,
                server_id_filter=getattr(config, "server_id_filter", None),
                carried_state=continuation["state"],
                continuation_context=context,
                return_result=True,
                library_name=context.get("library_name", ""),
                **hooks,
            )
            result = {"outcome": resumed["outcome"]}
            if context.get("warning"):
                result["warning"] = context["warning"]
            if "webhook_resolution" in context:
                resolution = dict(context["webhook_resolution"])
                inputs = resolution.get("input_by_canonical", {})
                failed_inputs, node_failed = split_node_failures(
                    resumed.get("failed_paths", []), resumed.get("node_failures", {}), inputs
                )
                resolution["unresolved_paths"] = list(dict.fromkeys(resolution.get("unresolved_paths", [])))
                resolution["failed_paths"] = list(dict.fromkeys(failed_inputs))
                resolution["node_failed"] = {**resolution.get("node_failed", {}), **node_failed}
                resolution["resolved_count"] = max(0, resolution["total_paths"] - len(resolution["unresolved_paths"]))
                result["webhook_resolution"] = resolution
            return result
        sid_filter = getattr(config, "server_id_filter", None)
        sid_filter = sid_filter if isinstance(sid_filter, str) and sid_filter else None
        mode = _classify_processing_mode(config)

        if mode == "recently_added":
            scan_warnings: list[str] = []
            outcome_counts = _run_recently_added_multi_server(
                config,
                selected_gpus=selected_gpus,
                server_id_filter=sid_filter,
                library_ids=getattr(config, "recently_added_library_ids", None) or None,
                # Measured now, after the job gate: a run that waited for a slot still lists from its window's start.
                lookback_hours=max(
                    0.0, (_utcnow() - cast(datetime, config.recently_added_since)).total_seconds() / 3600
                ),
                warnings_out=scan_warnings,
                follow_up_kinds=getattr(config, "recently_added_follow_up_kinds", None),
                make_previews=getattr(config, "recently_added_make_previews", True),
                **hooks,
            )
            result = {"outcome": outcome_counts}
            if scan_warnings:
                result["warning"] = " | ".join(scan_warnings)
            return result

        # Defense in depth (BEFORE either full-scan branch): a job marked
        # as webhook-origin but missing webhook_paths is malformed —
        # likely an auto-requeue after restart where the path list got
        # lost. Refuse outright; never let a webhook job degrade into a
        # full-library scan. Tested in
        # tests/test_orchestrator_webhook_fallthrough.py.
        if mode == "refuse_malformed_webhook":
            logger.error(
                "Refusing to run job as full library scan: it came from a webhook "
                "({!r}) but lost its file list, which a restart can cause. "
                "Send the webhook again to process the file.",
                getattr(config, "webhook_source", None),
            )
            empty_outcome = {r.value: 0 for r in ProcessingResult}
            return {
                "outcome": empty_outcome,
                "error": "webhook_paths_missing",
                "warning": "Couldn't process this webhook: its file list was lost. Send the webhook again.",
            }

        if _should_use_multi_server_full_scan(config):
            library_ids = list(getattr(config, "plex_library_ids", None) or [])
            logger.info(
                "Scanning every enabled server that matches this job's server choice ({!r}).",
                sid_filter,
            )
            scan_warnings = []
            outcome_counts = _run_full_scan_multi_server(
                config,
                selected_gpus=selected_gpus,
                server_id_filter=sid_filter,
                library_ids=library_ids or None,
                library_ids_by_server=getattr(config, "library_ids_by_server", None),
                warnings_out=scan_warnings,
                **hooks,
            )
            result = {"outcome": outcome_counts}
            if scan_warnings:
                # Joined warning string the job_runner pipes into
                # ``complete_job(warning=...)`` — flips the dashboard
                # badge from green "completed" to amber "completed
                # with warning" so a silently-failed enumeration
                # doesn't masquerade as a successful run.
                result["warning"] = " | ".join(scan_warnings)
            return result

        from ..web.settings_manager import get_settings_manager

        saved_servers = get_settings_manager().get("media_servers")
        if saved_servers is not None and not saved_servers:
            # The server list exists and is empty: the last server was deleted. The old flat Plex settings and
            # PLEX_* variables may still name it, so don't rebuild it from them.
            message = "No media servers are set up. Add one on the Servers page, then run the job again."
            logger.error(message)
            return {"outcome": {r.value: 0 for r in ProcessingResult}, "warning": message}

        # No Plex connection is opened here: the dispatch connects per path, so a Plex outage can't stop files only
        # Emby or Jellyfin own.
        clear_failures()

        # Every configured server, so the dispatch can fan out to all owning publishers. The single-Plex shim is only
        # for settings that never had a server list.
        if saved_servers is None:
            from ..servers.registry import ServerRegistry

            registry = ServerRegistry.from_legacy_config(config)
        else:
            registry = _build_multi_server_registry()
            if registry is None:
                raise RuntimeError("Could not load the media server configuration")

        # Mutable accumulators threaded through the phase helpers. A dict
        # rather than several `nonlocal` ints because the phase helpers
        # are module-level functions, not closures.
        totals = {"processed": 0, "successful": 0, "failed": 0, "cancelled": False}
        aggregate_outcome = {r.value: 0 for r in ProcessingResult}

        dispatch_started = False

        def _dispatch_items(items: list, library_name: str) -> dict:
            """Submit ``items`` to the shared dispatcher and wait for them."""
            nonlocal dispatch_started
            start_hook = None if dispatch_started else on_dispatch_start
            dispatch_started = True
            return _dispatch_processable_items(
                [(None, item) for item in items],
                config=config,
                registry=registry,
                selected_gpus=selected_gpus,
                server_id_filter=getattr(config, "server_id_filter", None),
                label=library_name,
                return_result=True,
                library_name=library_name,
                continuation_context=work_context,
                **{**hooks, "on_dispatch_start": start_hook},
            )

        if mode == "webhook_paths":
            webhook_resolution_payload = _run_webhook_paths_phase(
                config,
                registry,
                dispatch_items=_dispatch_items,
                progress_callback=progress_callback,
                cancel_check=cancel_check,
                job_id=job_id,
                totals=totals,
                aggregate_outcome=aggregate_outcome,
                continuation_context=work_context,
            )
            return_data = {"webhook_resolution": webhook_resolution_payload}
        else:
            ok = _run_plex_full_scan_phase(
                config,
                registry,
                dispatch_items=_dispatch_items,
                progress_callback=progress_callback,
                cancel_check=cancel_check,
                totals=totals,
                aggregate_outcome=aggregate_outcome,
                work_context=work_context,
            )
            if work_context.get("warning"):
                return_data["warning"] = work_context["warning"]
            if not ok:
                return {
                    "outcome": aggregate_outcome,
                    "warning": (
                        "Couldn't list the Plex libraries, so nothing was processed. Check that Plex is reachable and "
                        "that the token on the server's Connection tab is valid."
                    ),
                }

        summary = _format_outcome_summary(aggregate_outcome)
        if totals["cancelled"]:
            logger.info("Processing stopped by cancellation: {}", summary)
        else:
            logger.info("Processing complete: {}", summary)

        _maybe_log_path_mapping_misconfig(aggregate_outcome, totals["processed"], mode)

        # The app log's copy: the job log gets its failed-files list from the job runner, which every scan mode reaches.
        with logger.contextualize(**{JOB_LOG_SKIP: True}):
            log_failure_summary()

        return_data["outcome"] = aggregate_outcome

        return return_data

    except JobParked:
        raise
    except KeyboardInterrupt:
        logger.info("Received an interrupt signal. Shutting down.")
        return None
    except ConnectionError as e:
        logger.error(
            "Couldn't reach Plex while running this job ({}). The job stopped. Check that Plex is running and "
            "that the URL and token on the server's Connection tab are right, then run the job again.",
            e,
        )
        return None
    except Exception:
        logger.exception(
            "This job stopped on an unexpected error (details above). Other jobs keep running. Please report it at "
            "https://github.com/stevezau/media_preview_generator/issues."
        )
        raise
    finally:
        try:
            if os.path.isdir(config.working_tmp_folder):
                shutil.rmtree(config.working_tmp_folder)
                logger.debug("Cleaned up working temp folder: {}", config.working_tmp_folder)
        except Exception as cleanup_error:
            logger.warning(
                "Couldn't delete the temp folder {}: {}. Delete it by hand if it grows.",
                config.working_tmp_folder,
                cleanup_error,
            )
