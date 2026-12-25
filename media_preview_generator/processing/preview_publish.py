"""Makes the previews for one file: one frame extraction, published to every server that owns it."""

from __future__ import annotations

import os
import time
from collections.abc import Collection, Sequence
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, cast

import requests
from loguru import logger

from ..library_health.failures import clear_failure, record_failure
from ..library_health.models import Feature
from ..logging_config import per_file_logger
from ..nodes import executor, remote_ops
from ..output import BifBundle, adapter_for_server
from ..output.base import OutputAdapter
from ..output.journal import (
    clear_meta,
    describe_source_change,
    outputs_have_content,
    outputs_older,
    write_meta,
)
from ..output.plex_hash import SourceFileChangedError, SourceFingerprint, get_source_fingerprint, same_source
from ..results_versions.registry import PREVIEWS_VERSION
from ..servers.base import MediaServer, ServerType, chapter_thumbnails_on
from ..servers.ownership import find_library_matches
from ..servers.plex_scheduled_jobs import (
    cached_settings,
    held_jobs,
    job_names,
    window_open,
    window_text,
)
from ..utils import JOB_CONTINUES, VIDEO_EXTENSIONS, redact_secrets
from . import plex_held_rereads
from .ffmpeg_exits import (
    FALLBACK_CODEC,
    NO_DECODER_SUMMARY,
    CancellationError,
    CodecNotSupportedError,
    FfmpegStartError,
    WorkingFolderError,
    gpu_fallback_announcement,
    working_folder_failure,
)
from .frame_cache import get_frame_cache
from .generator import generate_images
from .plex_refresh import enqueue_plex_refresh, plex_refresh_asked
from .preview_cleanup import cleanup_orphaned_outputs
from .preview_sources import (
    frame_extraction_key,
    outputs_fresh,
    probe_sibling_mounts,
    source_missing_result,
    try_reuse_existing_bif,
)
from .publish_results import (
    PUBLISHED_LIKE_STATUSES,
    SOURCE_CHANGED_MESSAGE,
    MultiServerResult,
    MultiServerStatus,
    PublisherResult,
    PublisherStatus,
    aggregate_status,
    summarise_results,
    with_cut_short_note,
    with_folder_reasons,
)

if TYPE_CHECKING:
    from ..config import Config
    from ..servers.plex import PlexServer
    from ..servers.registry import ServerRegistry


def is_bulk_scan(source: str | None, config) -> bool:
    """True when Plex's per-part hash may stand in for reading the file (after a name + size match).

    Webhook and path-only dispatches hash the file, since Plex may not have rescanned it yet.
    """
    return not (source or getattr(config, "webhook_source", None) or getattr(config, "webhook_paths", None))


def resolve_publishers(
    canonical_path: str,
    registry: ServerRegistry,
    *,
    item_id_by_server: dict[str, str] | None = None,
) -> list[tuple[MediaServer, OutputAdapter, str | None]]:
    """Walk owning servers and pair each with the right adapter.

    Returns ``[(server, adapter, item_id)]`` tuples. ``item_id`` is the
    caller-supplied hint when the dispatcher already knows it (e.g. the
    webhook router). Servers without an instantiable adapter are
    skipped with a warning.

    Servers that exclude this path via their per-server ``exclude_paths``
    rules are filtered out — letting users have different exclusion
    policies per server (e.g. skip a path on Jellyfin but still publish
    it on Plex).
    """
    from ..config import is_path_excluded

    publishers: list[tuple[MediaServer, OutputAdapter, str | None]] = []
    item_id_hints = item_id_by_server or {}

    matched_ids = {match.server_id for match in registry.find_owning_servers(canonical_path)}
    # Hints from the dispatcher are authoritative — if a Plex /tree call
    # already named the item, we trust the path lives on that server even
    # when the registry's library path-prefix matcher disagrees (common
    # when the test suite stubs Plex without populating library remote
    # paths, or when a user opens a one-off webhook with a path outside
    # the configured library roots). A hinted server whose library holds the path with Previews off is the user's
    # choice, though, not a stale cache, so it doesn't publish.
    hinted_ids = set(item_id_hints.keys()) - matched_ids
    if hinted_ids:
        hinted_ids -= {match.server_id for match in find_library_matches(canonical_path, registry.configs())}

    # Configured order, so the order servers publish in and lend their previews in is the same on every run.
    for cfg in registry.configs():
        if cfg.id not in matched_ids and cfg.id not in hinted_ids:
            continue
        server = registry.get(cfg.id)
        if server is None:
            logger.debug("Publisher candidate {} has no live client; skipping", cfg.id)
            continue

        # Defense in depth: matched_ids is already gated by
        # server_owns_path (which checks enabled), but item_id_hints
        # comes from upstream callers (the webhook router today, others
        # tomorrow) and could otherwise revive a disabled server here.
        if not cfg.enabled:
            logger.debug(
                "Publisher candidate {!r} ({}) is disabled. Skipping it, although a hint named it.",
                cfg.name,
                cfg.id,
            )
            continue

        # Per-server exclude filter — same shape as the legacy global
        # exclude_paths setting, just scoped to one server.
        if cfg.exclude_paths and is_path_excluded(canonical_path, cfg.exclude_paths):
            logger.info(
                "Skipping {} on {!r} ({}): it matches that server's exclude paths. "
                "Other servers may still get this file.",
                canonical_path,
                cfg.name,
                cfg.id,
            )
            continue

        adapter = adapter_for_server(cfg)
        if adapter is None:
            continue

        publishers.append((server, adapter, item_id_hints.get(cfg.id)))

    return publishers


def _owners_for(
    canonical_path: str,
    registry: ServerRegistry,
    *,
    item_id_by_server: dict[str, str] | None,
    server_id_filter: str | Collection[str] | None,
) -> tuple[list[tuple[MediaServer, OutputAdapter, str | None]], list[tuple[MediaServer, OutputAdapter, str | None]]]:
    """The servers holding ``canonical_path``, and those of them this job may publish to.

    Returns:
        ``(owners, publishers)``. A job pinned to some servers publishes to those only, but may still borrow another
        owner's current preview of the same file (#441).
    """
    owners = resolve_publishers(canonical_path, registry, item_id_by_server=item_id_by_server)
    return owners, [owner for owner in owners if pin_includes(server_id_filter, owner[0].id)]


def _resolve_item_id_for(
    server: MediaServer, canonical_path: str, hint: str | None, lookup_errors: dict[str, str] | None = None
) -> str | None:
    """Get an item id for a server, preferring the dispatcher's hint.

    When the caller (webhook router, scan loop) already knows the
    server's item id we use it directly. Otherwise we ask the server
    via :meth:`MediaServer.find_item_id`; servers
    without a reverse-lookup implementation return ``None``, and why a server couldn't be asked is noted in
    ``lookup_errors`` under its id. The resolver
    policy calls this only when an ID is useful for output registration.

    INFO logs bracket the network call so an op tailing the log can
    tell *why* the dispatch is sitting idle when the lookup is slow.
    Jellyfin's Pass 2 fallback (1000-item enumeration) burns ~30s
    cold per call when the file isn't in the library — without these
    log lines that gap looks like a hang.
    """
    if hint:
        return hint
    basename = os.path.basename(canonical_path)
    logger.info("Looking up '{}' on {}…", basename, server.name)
    t0 = time.monotonic()
    try:
        result = server.find_item_id(canonical_path)
    except Exception as exc:
        why = redact_secrets(str(exc))
        logger.warning("Couldn't ask {} for '{}': {}", server.name, basename, why)
        if lookup_errors is not None:
            lookup_errors[server.id] = why
        return None
    elapsed = time.monotonic() - t0
    if result:
        logger.info("Found '{}' on {}: item {} ({:.1f}s)", basename, server.name, result, elapsed)
    else:
        # INFO: expected right after an import, on every lookup of every attempt, until the server's scan indexes the
        # file. The retry chain re-attempts; the line that ends a chain is the one that warns.
        logger.info(
            "'{}' not found on {} ({:.1f}s). Indexing may be delayed.",
            basename,
            server.name,
            elapsed,
        )
    return result


def _make_item_id_resolver(canonical_path: str, phase_callback=None, lookup_errors: dict[str, str] | None = None):
    """Per-dispatch memoising resolver with per-vendor lookup policy.

    Lookup policy depends on what each vendor's adapter actually needs
    and how much the lookup costs:

    * **Plex** — derive the bundle hash from the local file. No reverse
      lookup is needed to publish, even when metadata hints are stale.
    * **Emby** — sidecar BIF is filename-derived; the adapter never
      needs an id. ``trigger_refresh`` gracefully falls back to the
      path-based ``/Library/Media/Updated`` endpoint when id is None.
      Skip the lookup unconditionally when no hint is supplied —
      Sonarr/Radarr never provide Emby ids in practice.
    * **Jellyfin** — media-adjacent tile layout is filename-derived.
      Lookup is only worthwhile when the Media Preview Bridge plugin is
      installed (then it's ~200ms via the plugin's ``/ResolvePath`` and
      unlocks instant activation via ``SaveTrickplayInfo``). Without the
      plugin the lookup costs ~30s cold (Pass-2 enumeration) and buys
      nothing — the same path-based scan nudge fires either way.

      Off-media Jellyfin servers genuinely *need* the id (the path is
      GUID-keyed, so ``needs_server_metadata() == True``) AND genuinely
      *need* the plugin (only it registers data-folder tiles with the
      correct ``ThumbnailCount``). Off-media is therefore gated on
      plugin-installed by a *critical* readiness check, so the cached
      plugin probe below resolves the id for every correctly-configured
      off-media server. An off-media server with the plugin missing is a
      flagged misconfiguration: it can't produce valid output regardless,
      so skipping the lookup (→ ``SKIPPED_NOT_IN_LIBRARY`` → bounded
      retry → exhaust) is the right no-op, not an unsatisfiable loop to
      paper over here.

    Results are cached per dispatch so registration lookups do not repeat
    across sub-phases.
    """
    cache: dict[str, str | None] = {}

    def resolve(server: MediaServer, hint: str | None, *, ask_again: bool = False) -> str | None:
        # A lookup that failed may have been skipped for another file's unanswered request.
        if ask_again and lookup_errors is not None and lookup_errors.pop(server.id, None) is not None:
            cache.pop(server.id, None)
            server.forget_silence()
        if server.id in cache:
            return cache[server.id]
        if hint:
            cache[server.id] = hint
            return hint

        # Per-vendor lookup policy. See docstring.
        if not server.looks_up_item_id():
            cache[server.id] = None
            return None

        # Stamp the worker UI just before the potentially slow lookup;
        # without this the
        # worker card sits on a generic "Working…" the whole time,
        # indistinguishable from a hung thread.
        if phase_callback:
            phase_callback(f"Looking up the file on {server.name}…")
        result = _resolve_item_id_for(server, canonical_path, hint, lookup_errors)
        cache[server.id] = result
        return result

    return resolve


def _plex_library_id(server: PlexServer, canonical_path: str) -> str | None:
    """The Plex library holding this file, from the saved library folders; None when none is known."""
    config = server.server_config
    if config is None:
        return None
    matches = [m for m in find_library_matches(canonical_path, [config]) if m.server_id == server.id]
    return matches[0].library_id if matches else None


def _log_held_refresh(server: PlexServer, canonical_path: str, library_id: str | None) -> bool:
    """Tell the job log when Plex's scheduled jobs make the app wait for its maintenance window; True when it did.

    Uses only settings the refresh worker has already read, so a slow or offline Plex never stalls publishing.
    """
    settings = cached_settings(server.id)
    if settings is None or window_open(settings, datetime.now()) or chapter_thumbnails_on(server.server_config):
        return False
    jobs = held_jobs(settings, library_id)
    if not jobs:
        return False
    logger.info(
        "{}: Plex runs {} as a scheduled task, so it shows this preview during Plex's maintenance window ({}).",
        os.path.basename(canonical_path),
        job_names(jobs),
        window_text(settings),
    )
    return True


def _needs_new_preview_reason(server_name: str, paths: list[Path], canonical_path: str) -> str:
    """Say why ``server_name`` needs a new preview, naming what a user can check on disk (#444, #458).

    Args:
        server_name: The server's display name.
        paths: The outputs that were checked; empty when the server gave none.
        canonical_path: The source file.

    Returns:
        One sentence for the job log.
    """
    missing = [path for path in paths if not outputs_have_content([path])]
    if missing or not paths:
        where = f" (nothing at {missing[0]})" if missing else ""
        return f"{server_name} has no preview for this file yet{where}"
    change = describe_source_change(paths, canonical_path) or "its size or modified time differs"
    return f"{server_name} has a preview from before this file changed ({change})"


def _refresh_after_publish(
    server: MediaServer,
    item_id: str | None,
    canonical_path: str,
    deleted_paths: list[str] | None,
    *,
    new_output: bool = False,
) -> bool:
    """Ask the server to pick up previews; for Plex, only for new output or a file Plex doesn't show previews for."""
    if server.type is ServerType.PLEX:
        plex = cast("PlexServer", server)
        if new_output:
            library_id = _plex_library_id(plex, canonical_path)
            _log_held_refresh(plex, canonical_path, library_id)
            if not enqueue_plex_refresh(plex, canonical_path, item_id, library_id=library_id):
                plex_held_rereads.hold(plex.id, canonical_path, item_id=item_id, library_id=library_id)
            return True
        target = plex.unshown_item(canonical_path, item_id)
        if target is None or plex_refresh_asked(server.id, canonical_path, target):
            return False
        # True for a held re-read too: chapters must wait for the Analyze the maintenance-window flush sends.
        if plex_held_rereads.is_held(server.id, canonical_path):
            return True
        library_id = _plex_library_id(plex, canonical_path)
        queued = enqueue_plex_refresh(plex, canonical_path, target, library_id=library_id, quiet=True)
        if not queued:
            plex_held_rereads.hold(plex.id, canonical_path, item_id=target, library_id=library_id)
        if not _log_held_refresh(plex, canonical_path, library_id) and queued:
            logger.info(
                "{} isn't showing the previews for {} yet; asking it to re-read the file", server.name, canonical_path
            )
        # True for one held because the queue is full too: chapters must wait for that Analyze.
        return True
    if new_output:
        # A new preview is announced even to a server that was silent a moment ago: nothing would retry it.
        server.forget_silence()
    try:
        server.trigger_refresh(item_id=item_id, remote_path=canonical_path, deleted_paths=deleted_paths)
    except Exception as exc:
        logger.debug("trigger_refresh failed for {}: {}", server.name, exc)
    return False


def _already_current_result(
    server: MediaServer,
    adapter: OutputAdapter,
    item_id: str | None,
    output_paths: list[Path],
    canonical_path: str,
    deleted_paths: list[str] | None,
    lookup_error: str | None = None,
    awaiting_registration: bool = False,
) -> PublisherResult:
    """The row of a server whose preview is on disk and current, telling the server only what it still needs.

    Nothing was written, so Emby and Jellyfin without the plugin have nothing new to read unless a replaced file was
    deleted. Plex is asked when it doesn't show the preview yet, and Jellyfin with the plugin so that a preview saved
    before it indexed the file gets registered.

    Args:
        server: The server that owns the output.
        adapter: The server's preview format.
        item_id: The server's id for the file, when known.
        output_paths: The current outputs.
        canonical_path: The source file.
        deleted_paths: Files an upgrade webhook reports as deleted.
        lookup_error: Why the server couldn't be asked for the file, when it couldn't.
        awaiting_registration: This is a retry of a preview the server hasn't registered yet.

    Returns:
        ``PUBLISHED_PENDING_REGISTRATION`` when the server still has to index the file, or a retry couldn't register
        it (so it is retried), else ``SKIPPED_OUTPUT_EXISTS``.
    """
    # For a scan: only a plugin known to be there, on a server that answers, or with Jellyfin down every current file
    # would wait and be retried. A file already waiting keeps waiting until the server says it has it.
    needs_registration = server.looks_up_item_id(if_unanswered=awaiting_registration)
    registered = not needs_registration or (item_id is not None and server.register_preview(item_id))
    refresh_requested = False
    if server.type is ServerType.PLEX or needs_registration or deleted_paths:
        refresh_requested = _refresh_after_publish(server, item_id, canonical_path, deleted_paths)
    if needs_registration and (item_id is None or (awaiting_registration and not registered)):
        status = PublisherStatus.PUBLISHED_PENDING_REGISTRATION
        if lookup_error and item_id is None:
            why = f"couldn't be asked for the file ({lookup_error})"
        elif item_id is None:
            why = "hasn't indexed the file yet"
        else:
            why = "couldn't add it yet"
        message = f"{server.name} already has this preview but {why}. It will be retried."
    else:
        status = PublisherStatus.SKIPPED_OUTPUT_EXISTS
        message = "The preview is already up to date"
    return PublisherResult(
        server_id=server.id,
        server_name=server.name,
        adapter_name=adapter.name,
        status=status,
        output_paths=output_paths,
        message=message,
        frame_source="output_existed",
        plex_refresh_requested=refresh_requested,
    )


def _publish_one(
    server: MediaServer,
    adapter: OutputAdapter,
    bundle: BifBundle,
    item_id: str | None,
    *,
    skip_if_exists: bool,
    frame_source: str = "extracted",
    deleted_paths: list[str] | None = None,
    lookup_error: str | None = None,
    awaiting_registration: bool = False,
) -> PublisherResult:
    """Run one publisher; convert *expected* failures into a :class:`PublisherResult`.

    Only catches the runtime/IO/network/value exceptions adapters
    legitimately raise in their published contract. Programming errors
    (AttributeError, AssertionError, etc.) propagate so genuine bugs
    surface as test failures or 5xx responses instead of silently
    becoming a per-publisher ``FAILED`` row.

    ``frame_source`` records where the frames in ``bundle`` came from and
    is forwarded onto the result for UI display. The skip-if-exists path
    overrides this with ``"output_existed"`` because in that branch the
    publisher didn't need any frames at all.

    ``deleted_paths`` (Radarr/Sonarr ``deletedFiles[]`` from upgrade
    webhooks) is forwarded to ``server.trigger_refresh`` so the server
    drops its stale library row for the replaced source path.
    ``lookup_error`` says why the server couldn't be asked for the file, so
    a missing ``item_id`` isn't then reported as "not in the library".
    """
    # Off-media Jellyfin requires an item GUID; a missing lookup means
    # its destination cannot yet be resolved. This
    # is the "the file isn't in this server's library" case — different
    # from a hard failure. Catching it here gives the user a clean, actionable
    # message instead of the cryptic "publish-time bookkeeping" ValueError
    # that compute_output_paths would otherwise raise. Also nudges the
    # server to scan (best-effort; Plex's partial scan is rate-limited per
    # folder inside plex_client.trigger_plex_partial_scan, so a nudge sent
    # within a minute of another for the same folder is dropped and a later
    # attempt sends it). The dispatcher then schedules a retry on
    # SKIPPED_NOT_IN_LIBRARY so the next attempt picks up the
    # freshly-indexed item.
    if adapter.needs_server_metadata() and item_id is None:
        scan_requested = False
        try:
            scan_requested = server.trigger_refresh(item_id=None, remote_path=bundle.canonical_path)
        except Exception as exc:
            logger.debug("Scan-nudge for not-in-library item failed on {}: {}", server.name, exc)
        return PublisherResult(
            server_id=server.id,
            server_name=server.name,
            adapter_name=adapter.name,
            status=PublisherStatus.SKIPPED_NOT_IN_LIBRARY,
            message=(
                f"Couldn't ask {server.name} for this file ({lookup_error}). It will be retried."
                if lookup_error
                else f"This file isn't in {server.name}'s library yet. "
                f"{'A scan was requested and it' if scan_requested else 'It'} will be retried. If it never "
                f"appears, the file is probably outside every library folder of {server.name}."
            ),
            frame_source=frame_source,
        )

    try:
        output_paths = adapter.compute_output_paths(bundle, server, item_id)
        if bundle.source_fingerprint is not None and not same_source(
            get_source_fingerprint(bundle.canonical_path), bundle.source_fingerprint
        ):
            raise SourceFileChangedError("Source file changed while resolving preview output")
    except (TypeError, ValueError, OSError, RuntimeError, requests.RequestException) as exc:
        logger.warning(
            "Couldn't work out where to save previews for server {!r}: {}. "
            "The server may be unreachable or may have rejected this app's request. "
            "Check that it is running and the URL and credentials on its Connection tab.",
            server.name,
            exc,
        )
        return PublisherResult(
            server_id=server.id,
            server_name=server.name,
            adapter_name=adapter.name,
            status=PublisherStatus.FAILED,
            message=f"Couldn't work out where to save the preview: {exc}",
            frame_source=frame_source,
        )

    # Skip when every output exists AND, for outputs that aren't content-addressed, the journal
    # proves the source hasn't changed since the last publish. The journal check guards
    # against the "Sonarr quality upgrade" case: file replaced in place,
    # outputs still on disk, but stale — mtime+size mismatch forces
    # regeneration. A missing note counts as fresh (outputs from before
    # the journal existed); a note that doesn't match falls through to publish.
    if skip_if_exists and output_paths and outputs_fresh(adapter, output_paths, bundle.canonical_path):
        return _already_current_result(
            server,
            adapter,
            item_id,
            output_paths,
            bundle.canonical_path,
            deleted_paths,
            lookup_error,
            awaiting_registration,
        )

    if item_id is not None:
        server.refresh_if_file_changed(item_id, bundle.canonical_path)
    replaced_plex_preview = adapter.content_addressed and outputs_have_content(output_paths)
    try:
        adapter.publish(bundle, output_paths)
        if not adapter.content_addressed:
            # Before the check below: the note says which file the output was made from, so a file replaced meanwhile
            # never matches it and the next run makes the preview again. A missing note would count as current.
            write_meta(
                output_paths,
                bundle.canonical_path,
                publisher=adapter.name,
                source_fingerprint=bundle.source_fingerprint,
            )
        if bundle.source_fingerprint is not None and not same_source(
            get_source_fingerprint(bundle.canonical_path), bundle.source_fingerprint
        ):
            raise SourceFileChangedError("Source file changed while publishing previews")
    except (TypeError, ValueError, OSError, RuntimeError, requests.RequestException) as exc:
        logger.warning(
            "Failed to write preview output for media server {!r} (format: {}): {}. "
            "Common causes: write permission denied on the output folder, disk full, "
            "or the destination path doesn't exist. Verify the output folder is writable.",
            server.name,
            adapter.name,
            exc,
        )
        return PublisherResult(
            server_id=server.id,
            server_name=server.name,
            adapter_name=adapter.name,
            status=PublisherStatus.FAILED,
            output_paths=output_paths,
            message=f"Could not write preview file: {exc}",
            frame_source=frame_source,
        )

    if adapter.content_addressed:
        # Notes written by older versions beside a bundle BIF are no longer read.
        clear_meta(output_paths)
        if replaced_plex_preview:
            # Plex keeps each preview's frame layout in memory and never re-reads a rewritten file; only a restart
            # clears it (proven on Plex 1.43, #414).
            logger.warning(
                "Replaced the previews of {} on {}. If someone played this video's previews since Plex "
                "last started, Plex shows broken preview images for it until Plex restarts.",
                bundle.canonical_path,
                server.name,
            )

    # First, so that nothing else sent about the file can stand in its way.
    registered = item_id is not None and server.register_preview(item_id)
    refresh_requested = _refresh_after_publish(server, item_id, bundle.canonical_path, deleted_paths, new_output=True)

    # Tiles are on disk but the server doesn't know about them: a retry looks the file up again and registers it.
    if not registered and server.looks_up_item_id():
        if lookup_error and item_id is None:
            message = f"Preview saved. Couldn't ask {server.name} for the file ({lookup_error}), so it will be added on a retry"
        elif item_id is not None:
            message = f"Preview saved. {server.name} couldn't add it yet, so it will be added on a retry"
        else:
            message = f"Preview saved, waiting for {server.name} to index the file so it can be added (will retry)"
        return PublisherResult(
            server_id=server.id,
            server_name=server.name,
            adapter_name=adapter.name,
            status=PublisherStatus.PUBLISHED_PENDING_REGISTRATION,
            output_paths=output_paths,
            message=message,
            frame_source=frame_source,
        )

    return PublisherResult(
        server_id=server.id,
        server_name=server.name,
        adapter_name=adapter.name,
        status=PublisherStatus.PUBLISHED,
        output_paths=output_paths,
        message="Published",
        frame_source=frame_source,
        plex_refresh_requested=refresh_requested,
    )


def regenerates(regenerate: bool | Collection[str], server_id: str) -> bool:
    """Whether this run makes ``server_id``'s previews again: every server's (True) or the listed servers'."""
    return regenerate if isinstance(regenerate, bool) else server_id in regenerate


def pin_includes(server_id_filter: str | Collection[str] | None, server_id: str) -> bool:
    """Whether a dispatch pin lets ``server_id`` publish: no pin = every server, a string = that server, a set of
    ids = those servers (a multi-server job's picks)."""
    if not server_id_filter:
        return True
    if isinstance(server_id_filter, str):
        return server_id == server_id_filter
    return server_id in server_id_filter


def _pin_label(server_id_filter: str | Collection[str]) -> str:
    """The pin as the log and the Files panel show it: one id, or the picked ids joined."""
    return server_id_filter if isinstance(server_id_filter, str) else ", ".join(sorted(server_id_filter))


def process_canonical_path_previews(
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
    deleted_paths: list[str] | None = None,
    source: str | None = None,
    check_only: bool = False,
    source_fingerprint: SourceFingerprint | None = None,
) -> MultiServerResult:
    """Process ``canonical_path`` and publish to every owning server.

    The single per-item entry point: consumes :class:`ServerRegistry`
    and the OutputAdapter pipeline. All callers — webhook router,
    full-library scans, scheduled re-checks, per-vendor processors —
    funnel through here.

    Args:
        canonical_path: Absolute local path of the source media file.
        registry: Server registry to resolve owning publishers from.
        config: Existing :class:`Config` for FFmpeg / GPU settings.
        item_id_by_server: Optional ``{server_id: item_id}`` hint —
            avoids a per-server lookup when the dispatcher already
            knows the id (typical for Plex / Emby / Jellyfin webhooks).
        regenerate: When True (or for the server ids listed), publish even if all output paths already
            exist on disk.
        source_fingerprint: The caller's own recent stat of ``canonical_path``
            (a regular file), which saves stating it again.
        check_only: When True, run every pre-FFmpeg step (publisher
            resolution, source-missing / sibling-mount-rebind probe, the
            all-fresh short-circuit and its ``trigger_refresh`` +
            ``cleanup_orphaned_outputs`` side effects) exactly as a normal
            call, then return
            :attr:`MultiServerStatus.NEEDS_GENERATION` at the FFmpeg
            boundary instead of extracting frames. Terminal outcomes
            (``SKIPPED``, ``PUBLISHED`` pending-registration, ``NO_OWNERS``,
            ``SKIPPED_FILE_NOT_FOUND``, ``SKIPPED_SOURCE_GONE``) return exactly as they do without
            this flag — they never reach the FFmpeg boundary. The full-scan
            orchestrator uses this so its high-concurrency scan phase can
            decide whether to spend a (capped) generation permit before any
            FFmpeg can run. Default callers leave this False and never
            observe ``NEEDS_GENERATION``.

    Returns:
        :class:`MultiServerResult` aggregating per-publisher outcomes.
    """
    # Single line that ties every downstream log entry back to this dispatch.
    # On a server with N webhooks/min, this is the breadcrumb that lets ops
    # answer "what happened to this file?" without grep-searching for
    # disconnected log lines. The checking stage runs this for every file of a
    # scan, most of them already done (4 INFO lines each were 92% of a 12 h
    # log), so its breadcrumbs are DEBUG; a file it hands to a worker is
    # dispatched again there at INFO.
    breadcrumb_level = "DEBUG" if check_only else "INFO"
    logger.log(
        breadcrumb_level,
        "Processing previews for {}{}",
        canonical_path,
        " (regenerating)" if regenerate else "",
    )

    reuse_sources, publishers = _owners_for(
        canonical_path, registry, item_id_by_server=item_id_by_server, server_id_filter=server_id_filter
    )
    if server_id_filter and reuse_sources and not publishers:
        logger.info(
            "{} skipped: this job is limited to {}, which have no Previews library holding it. "
            "Other servers have it, but this job doesn't cover them.",
            canonical_path,
            _pin_label(server_id_filter),
        )
        return MultiServerResult(
            canonical_path=canonical_path,
            status=MultiServerStatus.NO_OWNERS,
            message=f"No Previews library of this job's servers ({_pin_label(server_id_filter)}) holds this file",
        )
    if not publishers:
        logger.info(
            "{} isn't in any enabled library, so it is skipped. Enable its library on the server to include it.",
            canonical_path,
        )
        return MultiServerResult(
            canonical_path=canonical_path,
            status=MultiServerStatus.NO_OWNERS,
            message="No server has an enabled library holding this file",
        )

    logger.log(
        breadcrumb_level,
        "{} server(s) hold {}: {}",
        len(publishers),
        canonical_path,
        ", ".join(f"{srv.name}" for srv, _adapter, _hint in publishers),
    )

    # Read before the file can be found on another disk: a retry lists the path the job was given.
    waiting_servers = {
        server_id
        for server_id, status in config.retry_owed.get(canonical_path, {}).items()
        if status == PublisherStatus.PUBLISHED_PENDING_REGISTRATION.value
    }

    if source_fingerprint is None and not os.path.isfile(canonical_path):
        # Issue #266 — a folder (TV series root, season dir) reached the
        # worker. Manual/webhook folder paths are normally expanded into
        # their video files upstream in _run_webhook_paths_phase; the only
        # folder that survives that is one with no recognised video files.
        # Say so plainly instead of the misleading "missing on disk /
        # wrong path mappings" message — the path is fine, it's just not a
        # video file, and no retry will turn a folder into one.
        if os.path.isdir(canonical_path):
            logger.warning(
                "{} is a folder with no video files (looked for {}). Pick a video file, or a folder that holds videos.",
                canonical_path,
                ", ".join(sorted(VIDEO_EXTENSIONS)),
            )
            return MultiServerResult(
                canonical_path=canonical_path,
                status=MultiServerStatus.NO_FRAMES,
                message=f"Path is a folder with no video files: {canonical_path}",
            )

        # Sibling-disk probe before declaring the source missing.
        # When the user runs multiple data disks under one logical view
        # (mergerfs, etc.), Plex's indexed path can go stale: file was at
        # /disk3/X.mkv when Plex scanned, then *arr's post-import
        # script moved it to /disk/X.mkv (or vice-versa). Plex still
        # serves the old path, dispatch lands on the wrong mount, the
        # disk-probe fails, and the user blames the BIF generator.
        #
        # Fix: gather every local_prefix from every enabled server's
        # path_mappings, find which one matches the current canonical_path,
        # then try the same trailing path under each SIBLING local_prefix.
        # First match wins. If none match, fall through to the original
        # SKIPPED_FILE_NOT_FOUND path (still retryable).
        rebound_path, sibling_candidates = probe_sibling_mounts(canonical_path, registry)
        if rebound_path:
            logger.info(
                "{} wasn't at its Plex path, but was found at {}. Plex's path is probably stale (the file moved "
                "between disks after import). Using the path where it is.",
                canonical_path,
                rebound_path,
            )
            canonical_path = rebound_path

            # Re-resolve publishers against the rebound path.
            # The original publisher list was built from the stale path
            # and may be missing servers whose libraries actually cover
            # the new disk (e.g. Plex library is rooted at /disk3,
            # Emby at /disk; canonical was /disk3/X.mkv,
            # publishers=[Plex] only; sibling probe rebinds to
            # /disk/X.mkv, but Emby — which owns /disk —
            # never gets added). Without this re-resolve the rebound
            # path silently skips Emby's publish.
            #
            # Idempotency: re-resolved publishers may differ from the
            # original. The pinned-server filter still applies; if the
            # pin's server no longer owns the rebound path we surface
            # the same NO_OWNERS path the gate above does.
            reuse_sources, publishers = _owners_for(
                canonical_path, registry, item_id_by_server=item_id_by_server, server_id_filter=server_id_filter
            )
            if server_id_filter and reuse_sources and not publishers:
                logger.info(
                    "After finding the file on another mount, the servers this job is limited to ({}) have no Previews "
                    "library holding {}. Skipping it.",
                    _pin_label(server_id_filter),
                    canonical_path,
                )
                return MultiServerResult(
                    canonical_path=canonical_path,
                    status=MultiServerStatus.NO_OWNERS,
                    message=(
                        f"No Previews library of this job's servers ({_pin_label(server_id_filter)}) holds the file "
                        "where it is now"
                    ),
                )
            if not publishers:
                logger.info(
                    "After finding the file on another mount, no enabled library covers {} on any server. Skipping it.",
                    canonical_path,
                )
                return MultiServerResult(
                    canonical_path=canonical_path,
                    status=MultiServerStatus.NO_OWNERS,
                    message="No server has an enabled library holding the file where it is now",
                )
            logger.info(
                "{} server(s) hold {}: {}",
                len(publishers),
                canonical_path,
                ", ".join(f"{srv.name}" for srv, _adapter, _hint in publishers),
            )
        else:
            return source_missing_result(canonical_path, registry, sibling_candidates)

    if source_fingerprint is None:
        try:
            source_fingerprint = get_source_fingerprint(canonical_path)
        except OSError as exc:
            return MultiServerResult(
                canonical_path=canonical_path,
                status=MultiServerStatus.FAILED,
                message=f"Couldn't read the video file: {exc}",
            )

    # A server whose preview folder can't be used fails here on its own; the others go on without it.
    unusable: list[PublisherResult] = []
    usable = []
    for server, adapter, hint in publishers:
        if problem := adapter.destination_problem(server):
            logger.warning("{}: {} (file: {})", server.name, problem, canonical_path)
            unusable.append(
                PublisherResult(
                    server.id,
                    server.name,
                    adapter.name,
                    PublisherStatus.FAILED,
                    message=problem,
                    folder_unusable=True,
                )
            )
        else:
            usable.append((server, adapter, hint))
    publishers = usable
    if not publishers:
        return MultiServerResult(
            canonical_path=canonical_path,
            status=MultiServerStatus.FAILED,
            publishers=unusable,
            message=with_folder_reasons(summarise_results(unusable, MultiServerStatus.FAILED), unusable),
        )

    def _result_if_source_gone() -> MultiServerResult | None:
        """The missing-source result when the file went away after the up-front check, else None."""
        if os.path.isfile(canonical_path):
            return None
        moved_to, sibling_candidates = probe_sibling_mounts(canonical_path, registry)
        return source_missing_result(canonical_path, registry, [] if moved_to else sibling_candidates)

    def _source_changed() -> bool:
        try:
            return not same_source(get_source_fingerprint(canonical_path), source_fingerprint)
        except OSError:
            return True

    def _source_changed_result(
        done: Sequence[PublisherResult] = (),
        unreached: Sequence[tuple[MediaServer, OutputAdapter, str | None]] = (),
    ) -> MultiServerResult:
        """FAILED, so the file is retried, with the rows of the servers already written and of those never reached."""
        rows = [*unusable, *done]
        rows += [
            PublisherResult(
                server_id=server.id,
                server_name=server.name,
                adapter_name=adapter.name,
                status=PublisherStatus.FAILED,
                message=SOURCE_CHANGED_MESSAGE,
            )
            for server, adapter, _hint in unreached
        ]
        return MultiServerResult(
            canonical_path=canonical_path,
            status=MultiServerStatus.FAILED,
            publishers=rows,
            message=SOURCE_CHANGED_MESSAGE,
        )

    # Pre-FFmpeg short-circuit: when every owning publisher's outputs
    # already exist AND the journal confirms the source hasn't changed
    # since the last publish, we can skip frame extraction entirely.
    # This handles the "Sonarr fires immediately, Plex's own webhook
    # follows 30 min later" scenario: the cache has expired but the
    # outputs are still on disk and still valid.
    #
    # When ``regenerate=True`` we deliberately bypass this and force a
    # fresh run. Each output's ``.meta`` note stays until a publish replaces
    # it: an output without a note counts as current, so dropping it early
    # would let a failed or cancelled run pass off the old preview.
    # ``compute_output_paths`` may need to read the source file; we tolerate
    # failures here and fall back to the full pipeline rather than
    # spuriously refusing to publish.
    # One helper for the three call sites below, so they ask every adapter about the same file in the same way.
    trust_server_hash = is_bulk_scan(source, config)

    def _probe_bundle() -> BifBundle:
        return BifBundle.for_lookup(
            canonical_path, source_fingerprint=source_fingerprint, trust_server_hash=trust_server_hash
        )

    # Per-dispatch memoiser for server reverse-lookups. Without this,
    # the "all_fresh" check, BIF-reuse probe, and publish loop each
    # re-burn the same Jellyfin Pass-2 enumeration (~30s cold).
    lookup_errors: dict[str, str] = {}
    resolve_item_id = _make_item_id_resolver(canonical_path, phase_callback=phase_callback, lookup_errors=lookup_errors)

    def _phase(text: str) -> None:
        if phase_callback:
            phase_callback(text)

    # A retry of a preview that waits to be registered: another file's unanswered request mustn't cost it this attempt.
    for server, _adapter, hint in publishers:
        if server.id in waiting_servers:
            server.forget_silence()
            # On its first refresh of a file replaced under the same name, Jellyfin drops the item's trickplay. Have
            # that happen before the tiles are looked for, or it takes away what is registered below.
            if item_id := resolve_item_id(server, hint):
                server.refresh_if_file_changed(item_id, canonical_path)

    # Servers whose preview an earlier version made, when this job redoes older previews. Only these are rewritten:
    # another server's current preview (and its ``.meta``) stays as it is.
    redo_previews = "previews" in getattr(config, "redo_older", ())
    older_server_ids: set[str] = set()
    forced_regenerate = regenerate
    if not regenerate:
        # "Checking existing previews…" belongs to the decoupled checking
        # stage (check_only=True, run on its own threads). When a generation
        # worker runs this same freshness probe before FFmpeg (check_only=
        # False), surfacing "Checking…" on the worker card reads as the old
        # "GPU worker stuck checking" bug — the worker is preparing to
        # generate, not sweeping the library. Label it accordingly.
        _phase("Checking existing previews…" if check_only else "Preparing to generate…")
        all_fresh = True
        fresh_checks = []
        for server, adapter, item_id_hint in publishers:
            try:
                item_id = resolve_item_id(server, item_id_hint)
                paths = adapter.compute_output_paths(_probe_bundle(), server, item_id)
            except Exception as exc:
                # Expected for a server that can't name the file yet (off-media Jellyfin without an item id) or can't
                # be read; anything else is a bug and keeps its traceback. The publish below reports the failure.
                expected = isinstance(exc, OSError | ValueError | RuntimeError)
                logger.opt(exception=not expected).log(
                    breadcrumb_level if expected else "WARNING",
                    "Needs a new preview: {}. Couldn't work out where {} keeps it ({}: {}).",
                    canonical_path,
                    server.name,
                    type(exc).__name__,
                    exc,
                )
                all_fresh = False
                if redo_previews:
                    continue
                break
            if not paths or not outputs_fresh(adapter, paths, canonical_path):
                # Says which server is behind and why, so a job re-making many previews can be explained (#444).
                logger.log(
                    breadcrumb_level,
                    "Needs a new preview: {}. {}",
                    canonical_path,
                    _needs_new_preview_reason(server.name, paths, canonical_path),
                )
                all_fresh = False
                if redo_previews:
                    continue  # the other servers still need their older previews found
                break
            if redo_previews and outputs_older(
                paths,
                content_addressed=adapter.content_addressed,
                since_epoch=getattr(config, "redo_previews_since", None),
                current_version=PREVIEWS_VERSION,
            ):
                logger.log(
                    breadcrumb_level,
                    "Redoing an older preview: {}. {} made it with an earlier version.",
                    canonical_path,
                    server.name,
                )
                older_server_ids.add(server.id)
                all_fresh = False
                continue
            fresh_checks.append((server, adapter, item_id, paths))
        if older_server_ids:
            # The frames are taken again; each server below keeps or replaces its own preview.
            regenerate = True
        if all_fresh:
            if _source_changed():
                return _source_changed_result()
            # DEBUG: the job's "Processing complete: … already existed" line counts these.
            logger.debug(
                "All previews for {} are already current. Skipping FFmpeg.",
                canonical_path,
            )
            results: list[PublisherResult] = list(unusable)
            for server, adapter, item_id, paths in fresh_checks:
                results.append(
                    _already_current_result(
                        server,
                        adapter,
                        item_id,
                        paths,
                        canonical_path,
                        deleted_paths,
                        lookup_errors.get(server.id),
                        server.id in waiting_servers,
                    )
                )
            # An upgrade webhook with deletedFiles[] can arrive for a file whose new outputs are
            # already on disk (duplicate fire, or a scan finished first); it must still remove the
            # old release's sidecars. Without a deletion signal, skip: the cleanup lists the media
            # folder, which is a network round trip per already-fresh file during a scan.
            if deleted_paths:
                try:
                    cleanup_orphaned_outputs(
                        canonical_path,
                        deleted_paths=deleted_paths,
                        registry=registry,
                    )
                except Exception as exc:
                    logger.warning(
                        "Couldn't clean up old previews for {}: {}. Previews of a replaced video may remain on disk.",
                        canonical_path,
                        exc,
                    )
            # A server still waiting to index the file makes this PUBLISHED, so the retry-scheduling block re-arms.
            fast_status = aggregate_status(results)
            if unusable:
                fast_message = with_folder_reasons(summarise_results(results, fast_status), unusable)
            elif fast_status is MultiServerStatus.PUBLISHED:
                fast_message = "Previews already on disk; will retry until the server indexes the file"
            else:
                fast_message = "All previews are already up to date"
            # The job runner queues one retry job for the job's pending files.
            return MultiServerResult(
                canonical_path=canonical_path,
                status=fast_status,
                publishers=results,
                frame_count=0,
                message=fast_message,
            )
    # check_only boundary: everything above here is the cheap pre-FFmpeg
    # work (resolution, source-missing/sibling-rebind probe, all-fresh
    # short-circuit + its cleanup/refresh side effects). All terminal outcomes (SKIPPED, PUBLISHED pending,
    # NO_OWNERS, SKIPPED_FILE_NOT_FOUND) have already returned. Reaching
    # here means the item genuinely needs frame extraction — so a
    # check_only caller stops now and reports NEEDS_GENERATION rather than
    # crossing into the heavy FFmpeg path below. This is the ONLY place
    # NEEDS_GENERATION is produced.
    if check_only:
        return MultiServerResult(
            canonical_path=canonical_path,
            status=MultiServerStatus.NEEDS_GENERATION,
            message="Previews are missing or out of date",
        )

    # Frame cache: the second+ webhook for the same file
    # within the cache TTL skips FFmpeg entirely. ``regenerate=True`` skips
    # the cache *read* (it must re-extract) but still shares the same
    # deterministic ``frames-<hash>/`` slot and re-populates it afterwards.
    #
    # Anchor the cache at ``tmp_folder`` (stable across jobs), NOT at
    # ``working_tmp_folder`` (a per-job subdir created by job_runner).
    # The cache MUST outlive a single job — that's the whole point of
    # cross-job/cross-server reuse. Using the per-job dir produced
    # "FrameCache singleton already initialised with base_dir=..."
    # errors on the second job in a process.
    _cache_root = getattr(config, "tmp_folder", None) or getattr(config, "working_tmp_folder", "")
    # Don't let an empty _cache_root collapse to a relative path — would
    # materialise the cache in CWD (often `/` under gunicorn).
    if not _cache_root:
        import tempfile as _tempfile

        _cache_root = _tempfile.gettempdir()
    cache = get_frame_cache(base_dir=os.path.join(_cache_root, "frame_cache"))
    extraction_key = frame_extraction_key(config)
    cache_hit: bool = False
    # The extraction and a sibling BIF's unpack empty the cache slot first. Until frames are stored again, an entry left
    # from before (a regenerate skips the lookup) describes frames that are gone, and frames written since have no
    # entry, so a run that stops short drops the entry and the slot folder.
    slot_emptied = False

    # Acquire the per-path lock first so the
    # subsequent cache.get / frame_dir_for / os.makedirs can't raise
    # without releasing it — every non-trivial step lives in the try
    # below whose finally always releases.
    #
    # The lock is taken whenever we touch the shared ``frames-<hash>/`` slot,
    # INCLUDING regenerate. A regenerate run empties that slot before
    # extracting (generate_images cleans it so it can't count a previous
    # run's frames); without the lock a concurrent non-regenerate dispatch
    # for the same path could be cache-HITting the very same directory and
    # reading those JPGs to build its BIF, and we'd delete them mid-read.
    generation_lock = cache.generation_lock(canonical_path)
    while not generation_lock.acquire(timeout=0.5):
        if cancel_check and cancel_check():
            raise CancellationError("Cancelled while waiting for another job on the same file")

    try:
        if not regenerate:
            # Per-path lock so simultaneous webhook fires for the same
            # canonical path serialise. The first thread generates; the
            # rest wait, then re-check the cache and hit it.
            #
            # Skipped for regenerate: it must re-extract, so it never reads
            # the cache — but it still holds the lock (above) because it
            # writes to the shared slot.
            cached = cache.get(canonical_path, extraction_key=extraction_key)
            if cached is not None:
                tmp_path = str(cached.frame_dir)
                frame_count = cached.frame_count
                cache_hit = True
                _phase("Reusing cached frames")
                logger.info(
                    "Reusing cached frames for {} ({} frames, no FFmpeg)",
                    canonical_path,
                    frame_count,
                )

        if not cache_hit and not regenerate and len(reuse_sources) > 1:
            _phase("Looking for another server's preview to reuse…")
            # Cross-server BIF reuse: if another publisher (typically
            # Plex) already has a fresh BIF for this canonical_path,
            # unpack it into the frame cache instead of re-running
            # FFmpeg for the sibling that's missing its output. This
            # is the "all servers selected, one already has BIF →
            # reuse for the others" path. We trust the freshness check
            # for staleness so a re-encoded source file still triggers a
            # genuine re-extract.
            #
            # Gated on more than one owning server because with a single
            # one the all_fresh short-circuit above has already taken the
            # "reuse the BIF" path; reaching here with one means *its* BIF
            # is stale, so unpacking it would serve frames from the
            # previous source-file revision.
            unpack_dest = str(cache.frame_dir_for(canonical_path))
            slot_emptied = True
            recovered = try_reuse_existing_bif(
                reuse_sources,
                canonical_path,
                unpack_dest,
                _probe_bundle,
                resolve_item_id,
                frame_interval_ms=config.thumbnail_interval * 1000,
            )
            if recovered:
                if _source_changed():
                    return _source_changed_result()
                tmp_path = unpack_dest
                frame_count = recovered
                cache_hit = True
                cache.put(
                    canonical_path,
                    frame_dir=Path(unpack_dest),
                    frame_count=recovered,
                    extraction_key=extraction_key,
                    source_fingerprint=source_fingerprint,
                )
                slot_emptied = False
                _phase("Reusing another server's preview")
                logger.info(
                    "Reusing thumbnails from an existing preview file for {} ({} thumbnails, no FFmpeg)",
                    canonical_path,
                    frame_count,
                )

        took_slow_path = False
        cut_short_s: float | None = None
        if not cache_hit:
            tmp_path = str(cache.frame_dir_for(canonical_path))
            os.makedirs(tmp_path, exist_ok=True)
            _phase("Extracting frames with FFmpeg…")
            logger.info("Extracting frames for {}", canonical_path)

        if not cache_hit:
            # Include server context. The dispatcher routes one canonical
            # path through one shared FFmpeg invocation that may serve multiple
            # publishers, whose own result lines name each server. Here we
            # identify the source config view.
            _server_tag = getattr(config, "server_display_name", None) or "shared"
            logger.info(
                "{}: starting FFmpeg on {} ({}) using {} (frames in {})",
                canonical_path,
                gpu or "the CPU",
                _server_tag,
                gpu_device_path or "no device",
                tmp_path,
            )
            # A remote worker's frames come from its node; everything around them stays here.
            extract = remote_ops.generate_images if executor.current_placement() else generate_images
            slot_emptied = True

            def _note_slow_path() -> None:
                nonlocal took_slow_path
                took_slow_path = True

            def _note_cut_short(video_end_s: float) -> None:
                nonlocal cut_short_s
                cut_short_s = video_end_s

            # A node's run doesn't report where the file ends.
            local_only = {} if executor.current_placement() else {"cut_short_callback": _note_cut_short}
            try:
                gen_result = extract(
                    canonical_path,
                    tmp_path,
                    gpu,
                    gpu_device_path,
                    config,
                    progress_callback,
                    ffmpeg_threads_override=ffmpeg_threads_override,
                    cancel_check=cancel_check,
                    pause_check=pause_check,
                    slow_path_callback=_note_slow_path,
                    **local_only,
                )
            except CodecNotSupportedError as exc:
                # The file went away mid-run: no other GPU or CPU can read it, so it isn't a GPU failure.
                if (gone := _result_if_source_gone()) is not None:
                    logger.debug("GPU run stopped for {}: the file is no longer on disk ({})", canonical_path, exc)
                    return gone
                # Re-raised so the worker sends the file to another GPU or the CPU; not a publisher failure. Worded by
                # the real cause: a stall or an I/O error is the disk's, not a codec the GPU doesn't support.
                logger.info("{}", gpu_fallback_announcement(getattr(exc, "kind", FALLBACK_CODEC), canonical_path))
                raise
            except CancellationError:
                # Cancellation (job cancelled / container restart mid-FFmpeg) is
                # NOT a frame-extraction failure — don't log the scary "corrupt
                # video file" traceback or mark it FAILED here. Re-raise so the
                # worker's CancellationError handler records it cleanly.
                logger.info("Frame extraction cancelled for {}. Stopping this file.", canonical_path)
                raise
            except (executor.NodeUnavailableError, executor.FileNotVisibleError):
                raise  # not this file's failure: the worker gives it back to the queue
            except WorkingFolderError as exc:
                # The folder's condition, not the file's: no traceback, and nothing of the run is published.
                message = working_folder_failure(exc, getattr(config, "tmp_folder", None))
                logger.error("{}: {}", canonical_path, message)
                return MultiServerResult(
                    canonical_path=canonical_path, status=MultiServerStatus.FAILED, message=message
                )
            except FfmpegStartError as exc:
                logger.error("{}: {}", canonical_path, exc)
                return MultiServerResult(
                    canonical_path=canonical_path, status=MultiServerStatus.FAILED, message=str(exc)
                )
            except Exception as exc:
                # It passed the up-front check and went away since (an upgrade replacing it mid-run).
                if (gone := _result_if_source_gone()) is not None:
                    logger.debug(
                        "Frame extraction stopped for {}: the file is no longer on disk ({}: {})",
                        canonical_path,
                        type(exc).__name__,
                        exc,
                    )
                    return gone
                logger.exception(
                    "Could not extract preview frames from {} ({}: {}). "
                    "The file is marked failed. It may be damaged, use an unsupported codec, or hit a crash in "
                    "FFmpeg's hardware acceleration. " + JOB_CONTINUES + " The app log has the traceback. If it keeps "
                    "happening on the same file, turn hardware acceleration off in Settings → Processing options → GPU device tuning.",
                    canonical_path,
                    type(exc).__name__,
                    exc,
                )
                return MultiServerResult(
                    canonical_path=canonical_path,
                    status=MultiServerStatus.FAILED,
                    message=f"Frame generation failed: {exc}",
                )

            frame_count = int(gen_result[1])
        else:
            gen_result = None

        if frame_count == 0 and gen_result is not None and gen_result[-1] == NO_DECODER_SUMMARY:
            # Already logged, once, by the FFmpeg run that found it.
            record_failure((Feature.PREVIEWS,), canonical_path, NO_DECODER_SUMMARY)
            return MultiServerResult(
                canonical_path=canonical_path, status=MultiServerStatus.NO_FRAMES, message=NO_DECODER_SUMMARY
            )

        # FFmpeg found the file gone (an upgrade replacing it mid-run): the same outcome as the checks around it.
        if frame_count == 0 and not cache_hit and (gone := _result_if_source_gone()) is not None:
            return gone

        if frame_count == 0:
            # Bake the diagnostic guidance into the message itself, not just
            # the log line. The Files panel's Details cell surfaces this
            # via record_file_result so the user can self-triage without
            # tailing the log.
            ms_message = (
                "FFmpeg produced 0 frames. The file may be damaged, use a codec "
                "this FFmpeg can't read, or have an empty video stream. Try playing "
                "it in a media player."
            )
            per_file_logger.info(
                "FFmpeg ran but produced no preview frames for {}. The file may be damaged, use a codec "
                "this FFmpeg can't read, or have an empty video stream. It is skipped.",
                canonical_path,
            )
            record_failure((Feature.PREVIEWS,), canonical_path, ms_message)
            return MultiServerResult(
                canonical_path=canonical_path,
                status=MultiServerStatus.NO_FRAMES,
                message=ms_message,
            )

        clear_failure((Feature.PREVIEWS,), canonical_path)

        if _source_changed():
            return _source_changed_result()

        # Store in cache only on a fresh generation; cache hits already
        # have an entry. Regenerate re-populates the slot too — that's
        # intended: it just re-extracted into the (now emptied) shared dir,
        # so the entry it writes describes exactly the frames on disk.
        if not cache_hit:
            cache.put(
                canonical_path,
                frame_dir=Path(tmp_path),
                frame_count=frame_count,
                extraction_key=extraction_key,
                source_fingerprint=source_fingerprint,
            )
            slot_emptied = False

        # Keep server attribution on each bundle while sharing frames and
        # the source snapshot across all destinations.
        def _bundle_for_server(server: MediaServer) -> BifBundle:
            return BifBundle(
                canonical_path=canonical_path,
                frame_dir=Path(tmp_path),
                server_display_name=server.name,
                source_fingerprint=source_fingerprint,
                trust_server_hash=trust_server_hash,
            )

        # Tag each publisher's result with where its frames came from so
        # the Job UI can render a distinct badge ("reused" vs "extracted").
        # The skip-if-exists branch inside _publish_one overrides this with
        # "output_existed" because in that case the publisher used no frames
        # at all.
        upstream_frame_source = "cache_hit" if cache_hit else "extracted"

        results = []
        for index, (server, adapter, item_id_hint) in enumerate(publishers):
            if _source_changed():
                return _source_changed_result(results, publishers[index:])
            _phase(f"Publishing to {server.name}…")
            item_id = resolve_item_id(server, item_id_hint, ask_again=True)
            outcome = _publish_one(
                server,
                adapter,
                _bundle_for_server(server),
                item_id,
                skip_if_exists=not regenerates(forced_regenerate, server.id) and server.id not in older_server_ids,
                frame_source=upstream_frame_source,
                deleted_paths=deleted_paths,
                lookup_error=lookup_errors.get(server.id),
                awaiting_registration=server.id in waiting_servers,
            )
            # One line per server, naming the file, so "which server got it?" can be read off the log.
            log_fn = logger.info
            if outcome.status not in PUBLISHED_LIKE_STATUSES and outcome.status not in (
                PublisherStatus.SKIPPED_OUTPUT_EXISTS,
                PublisherStatus.SKIPPED_NOT_IN_LIBRARY,
            ):
                log_fn = logger.warning
            log_fn(
                "{}: {} (file: {}, preview: {})",
                server.name,
                outcome.message,
                canonical_path,
                outcome.output_paths[0] if outcome.output_paths else "-",
            )
            results.append(outcome)

        results = [*unusable, *results]
        status = aggregate_status(results)

        summary = summarise_results(results, status)
        logger.info("Finished {}: {} ({} thumbnails)", canonical_path, summary, frame_count)

        # Orphan cleanup runs once at the end of the dispatch so it sees
        # the final on-disk state (any sidecars we just wrote count as
        # "live"). Two passes inside ``cleanup_orphaned_outputs``: targeted
        # via webhook ``deleted_paths`` and a sibling-folder sweep. Best-
        # effort — exceptions never propagate up to the dispatcher.
        try:
            cleanup_orphaned_outputs(
                canonical_path,
                deleted_paths=deleted_paths,
                registry=registry,
            )
        except Exception as exc:
            logger.warning(
                "Couldn't clean up old previews for {}: {}. Previews of a replaced video may remain on disk; "
                "the next job for a file in the same folder tries again.",
                canonical_path,
                exc,
            )

        return MultiServerResult(
            canonical_path=canonical_path,
            status=status,
            publishers=results,
            frame_count=frame_count,
            message=with_folder_reasons(with_cut_short_note(summary, status, cut_short_s), unusable),
            slow_path_interval=int(config.thumbnail_interval) if took_slow_path else None,
            cut_short_s=cut_short_s,
        )
    finally:
        # Cache entries persist for their TTL so subsequent webhooks hit them.
        if slot_emptied:
            cache.invalidate(canonical_path)
        # Release the generation lock so waiting concurrent dispatchers
        # for the same canonical path can wake up and hit the now-
        # populated cache.
        generation_lock.release()
