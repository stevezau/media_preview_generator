"""Makes the previews for one file: one frame extraction, published to every server that owns it."""

from __future__ import annotations

import os
import time
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from loguru import logger

from ..library_health.failures import clear_failure
from ..library_health.models import Feature
from ..output import adapter_for_server
from ..output.base import OutputAdapter
from ..output.journal import describe_source_change, outputs_have_content, outputs_older
from ..output.plex_hash import SourceFingerprint, get_source_fingerprint
from ..results_versions.registry import PREVIEWS_VERSION
from ..servers.base import MediaServer
from ..servers.ownership import find_library_matches
from ..utils import VIDEO_EXTENSIONS, redact_secrets
from .preview_cleanup import cleanup_orphaned_outputs
from .preview_frames import CACHE_HIT, Frames, FrameSlot, extract_frames, held_frame_slot, no_frames_result
from .preview_sources import (
    SourceFile,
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
from .publish_server import already_current_result, publish_one

if TYPE_CHECKING:
    from ..config import Config
    from ..servers.registry import ServerRegistry

# A server, how its previews are written, and the item id the caller already knows.
Publisher = tuple[MediaServer, OutputAdapter, str | None]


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
) -> list[Publisher]:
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

    publishers: list[Publisher] = []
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
) -> tuple[list[Publisher], list[Publisher]]:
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


@dataclass(frozen=True)
class _Located:
    """Where the file is and who holds it.

    ``holders`` is every server that does; ``publishers`` those of them this job may publish to. A job limited to some
    servers may still borrow another holder's current preview (#441).
    """

    canonical_path: str
    holders: list[Publisher]
    publishers: list[Publisher]


def _no_owners(canonical_path: str, message: str) -> MultiServerResult:
    return MultiServerResult(canonical_path=canonical_path, status=MultiServerStatus.NO_OWNERS, message=message)


def _log_holders(level: str, canonical_path: str, publishers: list[Publisher]) -> None:
    logger.log(
        level,
        "{} server(s) hold {}: {}",
        len(publishers),
        canonical_path,
        ", ".join(f"{srv.name}" for srv, _adapter, _hint in publishers),
    )


def _locate(
    canonical_path: str,
    registry: ServerRegistry,
    *,
    item_id_by_server: dict[str, str] | None,
    server_id_filter: str | Collection[str] | None,
    stated: bool,
    log_level: str,
) -> _Located | MultiServerResult:
    """Find the servers that hold the file, and the file itself.

    Args:
        stated: The caller has just stat'ed the file, so it is there.

    Returns:
        Where the file is, or its result when no server covers it or it isn't on disk.
    """
    holders, publishers = _owners_for(
        canonical_path, registry, item_id_by_server=item_id_by_server, server_id_filter=server_id_filter
    )
    if server_id_filter and holders and not publishers:
        logger.info(
            "{} skipped: this job is limited to {}, which have no Previews library holding it. "
            "Other servers have it, but this job doesn't cover them.",
            canonical_path,
            _pin_label(server_id_filter),
        )
        return _no_owners(
            canonical_path,
            f"No Previews library of this job's servers ({_pin_label(server_id_filter)}) holds this file",
        )
    if not publishers:
        logger.info(
            "{} isn't in any enabled library, so it is skipped. Enable its library on the server to include it.",
            canonical_path,
        )
        return _no_owners(canonical_path, "No server has an enabled library holding this file")

    _log_holders(log_level, canonical_path, publishers)
    if stated or os.path.isfile(canonical_path):
        return _Located(canonical_path, holders, publishers)

    # A folder (a series root, a season) reaches here only when it holds no video files: webhook and manual folder paths
    # are expanded upstream. The path is fine and no retry turns a folder into a video, so it isn't "missing" (#266).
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
    return _follow_moved_file(
        canonical_path, registry, item_id_by_server=item_id_by_server, server_id_filter=server_id_filter
    )


def _follow_moved_file(
    canonical_path: str,
    registry: ServerRegistry,
    *,
    item_id_by_server: dict[str, str] | None,
    server_id_filter: str | Collection[str] | None,
) -> _Located | MultiServerResult:
    """Look for a file that isn't at its path on the other mounts, before calling it missing.

    With several disks under one view (mergerfs), a post-import script can move a file after Plex scanned it, and Plex
    keeps serving the old path. The owners are worked out again for the new path: a server whose library is on that
    disk may not have held the old one.
    """
    rebound_path, sibling_candidates = probe_sibling_mounts(canonical_path, registry)
    if not rebound_path:
        return source_missing_result(canonical_path, registry, sibling_candidates)
    logger.info(
        "{} wasn't at its Plex path, but was found at {}. Plex's path is probably stale (the file moved "
        "between disks after import). Using the path where it is.",
        canonical_path,
        rebound_path,
    )
    holders, publishers = _owners_for(
        rebound_path, registry, item_id_by_server=item_id_by_server, server_id_filter=server_id_filter
    )
    if server_id_filter and holders and not publishers:
        logger.info(
            "After finding the file on another mount, the servers this job is limited to ({}) have no Previews "
            "library holding {}. Skipping it.",
            _pin_label(server_id_filter),
            rebound_path,
        )
        return _no_owners(
            rebound_path,
            f"No Previews library of this job's servers ({_pin_label(server_id_filter)}) holds the file "
            "where it is now",
        )
    if not publishers:
        logger.info(
            "After finding the file on another mount, no enabled library covers {} on any server. Skipping it.",
            rebound_path,
        )
        return _no_owners(rebound_path, "No server has an enabled library holding the file where it is now")
    _log_holders("INFO", rebound_path, publishers)
    return _Located(rebound_path, holders, publishers)


def _servers_awaiting_registration(config: Config, canonical_path: str) -> set[str]:
    return {
        server_id
        for server_id, status in config.retry_owed.get(canonical_path, {}).items()
        if status == PublisherStatus.PUBLISHED_PENDING_REGISTRATION.value
    }


def _drop_unusable_folders(
    publishers: list[Publisher], canonical_path: str
) -> tuple[list[Publisher], list[PublisherResult]]:
    """A server whose preview folder can't be used fails here on its own; the others go on without it."""
    usable: list[Publisher] = []
    unusable: list[PublisherResult] = []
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
    return usable, unusable


def _wake_waiting_servers(
    publishers: list[Publisher], waiting_servers: set[str], resolve_item_id, canonical_path: str
) -> None:
    """Before a retry of a preview that waits to be registered: another file's unanswered request mustn't cost it this
    attempt."""
    for server, _adapter, hint in publishers:
        if server.id in waiting_servers:
            server.forget_silence()
            # On its first refresh of a file replaced under the same name, Jellyfin drops the item's trickplay. Have
            # that happen before the tiles are looked for, or it takes away what is registered below.
            if item_id := resolve_item_id(server, hint):
                server.refresh_if_file_changed(item_id, canonical_path)


def _source_changed_result(
    canonical_path: str, done: Sequence[PublisherResult] = (), unreached: Sequence[Publisher] = ()
) -> MultiServerResult:
    """FAILED, so the file is retried, with the rows of the servers already written and of those never reached."""
    rows = [*done]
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


@dataclass(frozen=True)
class _ExistingPreviews:
    """What the servers already have for the file."""

    # (server, adapter, item_id, output_paths) of each server whose preview is current.
    current: list[tuple[MediaServer, OutputAdapter, str | None, list[Path]]]
    all_current: bool
    # Servers whose preview an earlier version made, when this job redoes older previews. Only these are rewritten:
    # another server's current preview (and its ``.meta``) stays as it is.
    older_server_ids: set[str]


def _check_existing(
    source: SourceFile, publishers: list[Publisher], resolve_item_id, config: Config, log_level: str
) -> _ExistingPreviews:
    """See which servers already have a current preview, stopping at the first that doesn't (unless redoing older ones).

    A server whose output can't be worked out counts as needing a new one; its publish then reports the failure.
    """
    redo_previews = "previews" in getattr(config, "redo_older", ())
    canonical_path = source.path
    current: list[tuple[MediaServer, OutputAdapter, str | None, list[Path]]] = []
    older_server_ids: set[str] = set()
    all_current = True
    for server, adapter, item_id_hint in publishers:
        try:
            item_id = resolve_item_id(server, item_id_hint)
            paths = adapter.compute_output_paths(source.lookup_bundle(), server, item_id)
        except Exception as exc:
            # Expected for a server that can't name the file yet (off-media Jellyfin without an item id) or can't
            # be read; anything else is a bug and keeps its traceback.
            expected = isinstance(exc, OSError | ValueError | RuntimeError)
            logger.opt(exception=not expected).log(
                log_level if expected else "WARNING",
                "Needs a new preview: {}. Couldn't work out where {} keeps it ({}: {}).",
                canonical_path,
                server.name,
                type(exc).__name__,
                exc,
            )
            all_current = False
            if redo_previews:
                continue
            break
        if not paths or not outputs_fresh(adapter, paths, canonical_path):
            # Says which server is behind and why, so a job re-making many previews can be explained (#444).
            logger.log(
                log_level,
                "Needs a new preview: {}. {}",
                canonical_path,
                _needs_new_preview_reason(server.name, paths, canonical_path),
            )
            all_current = False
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
                log_level,
                "Redoing an older preview: {}. {} made it with an earlier version.",
                canonical_path,
                server.name,
            )
            older_server_ids.add(server.id)
            all_current = False
            continue
        current.append((server, adapter, item_id, paths))
    return _ExistingPreviews(current, all_current, older_server_ids)


def _clean_up_old_previews(
    canonical_path: str, deleted_paths: list[str] | None, registry: ServerRegistry, afterwards: str
) -> None:
    """Remove previews of replaced videos. Best effort: a failure is logged, ending in ``afterwards``."""
    try:
        cleanup_orphaned_outputs(canonical_path, deleted_paths=deleted_paths, registry=registry)
    except Exception as exc:
        logger.warning(
            "Couldn't clean up old previews for {}: {}. Previews of a replaced video may remain on disk{}",
            canonical_path,
            exc,
            afterwards,
        )


def _all_current_result(
    canonical_path: str,
    existing: _ExistingPreviews,
    unusable: list[PublisherResult],
    *,
    registry: ServerRegistry,
    deleted_paths: list[str] | None,
    lookup_errors: dict[str, str],
    waiting_servers: set[str],
) -> MultiServerResult:
    """The file's result when every server has a current preview, so FFmpeg isn't run."""
    # DEBUG: the job's "Processing complete: … already existed" line counts these.
    logger.debug("All previews for {} are already current. Skipping FFmpeg.", canonical_path)
    results = list(unusable)
    for server, adapter, item_id, paths in existing.current:
        results.append(
            already_current_result(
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
    # An upgrade webhook with deletedFiles[] can arrive for a file whose new outputs are already on disk (duplicate
    # fire, or a scan finished first); it must still remove the old release's sidecars. Without a deletion signal, skip:
    # the cleanup lists the media folder, which is a network round trip per already-fresh file during a scan.
    if deleted_paths:
        _clean_up_old_previews(canonical_path, deleted_paths, registry, ".")
    # A server still waiting to index the file makes this PUBLISHED, so the job runner queues its retry.
    status = aggregate_status(results)
    if unusable:
        message = with_folder_reasons(summarise_results(results, status), unusable)
    elif status is MultiServerStatus.PUBLISHED:
        message = "Previews already on disk; will retry until the server indexes the file"
    else:
        message = "All previews are already up to date"
    return MultiServerResult(
        canonical_path=canonical_path,
        status=status,
        publishers=results,
        frame_count=0,
        message=message,
    )


def _borrow_frames(
    slot: FrameSlot,
    source: SourceFile,
    holders: list[Publisher],
    unusable: list[PublisherResult],
    resolve_item_id,
    config: Config,
    report_phase: Callable[[str], None],
) -> Frames | MultiServerResult | None:
    """Unpack another server's current preview (typically Plex's BIF) into the slot instead of running FFmpeg.

    Returns:
        The frames, None when no server has a preview to lend, or the file's result when it was replaced meanwhile.
    """
    report_phase("Looking for another server's preview to reuse…")
    frame_dir = slot.folder()
    slot.unstored = True
    count = try_reuse_existing_bif(
        holders,
        source.path,
        frame_dir,
        source.lookup_bundle,
        resolve_item_id,
        frame_interval_ms=config.thumbnail_interval * 1000,
    )
    if not count:
        return None
    if source.changed():
        return _source_changed_result(source.path, unusable)
    slot.store(frame_dir, count)
    report_phase("Reusing another server's preview")
    logger.info(
        "Reusing thumbnails from an existing preview file for {} ({} thumbnails, no FFmpeg)", source.path, count
    )
    return Frames(frame_dir, count, CACHE_HIT)


def _publish_to_each(
    source: SourceFile,
    publishers: list[Publisher],
    frames: Frames,
    unusable: list[PublisherResult],
    resolve_item_id,
    *,
    keeps_current: Callable[[str], bool],
    report_phase: Callable[[str], None],
    deleted_paths: list[str] | None,
    lookup_errors: dict[str, str],
    waiting_servers: set[str],
) -> list[PublisherResult] | MultiServerResult:
    """Publish the frames server by server, checking before each that the file is still the one they came from.

    Args:
        keeps_current: Whether a server's current preview is left as it is.

    Returns:
        The ``unusable`` servers' results followed by one per publisher, or the file's result when the file was replaced
        part-way.
    """
    results = list(unusable)
    for index, (server, adapter, item_id_hint) in enumerate(publishers):
        if source.changed():
            return _source_changed_result(source.path, results, publishers[index:])
        report_phase(f"Publishing to {server.name}…")
        item_id = resolve_item_id(server, item_id_hint, ask_again=True)
        outcome = publish_one(
            server,
            adapter,
            source.bundle_for(server, frames.frame_dir),
            item_id,
            skip_if_exists=keeps_current(server.id),
            frame_source=frames.origin,
            deleted_paths=deleted_paths,
            lookup_error=lookup_errors.get(server.id),
            awaiting_registration=server.id in waiting_servers,
        )
        _log_outcome(outcome, source.path)
        results.append(outcome)
    return results


def _log_outcome(outcome: PublisherResult, canonical_path: str) -> None:
    """One line per server, naming the file, so "which server got it?" can be read off the log."""
    expected = outcome.status in PUBLISHED_LIKE_STATUSES or outcome.status in (
        PublisherStatus.SKIPPED_OUTPUT_EXISTS,
        PublisherStatus.SKIPPED_NOT_IN_LIBRARY,
    )
    log = logger.info if expected else logger.warning
    log(
        "{}: {} (file: {}, preview: {})",
        outcome.server_name,
        outcome.message,
        canonical_path,
        outcome.output_paths[0] if outcome.output_paths else "-",
    )


def _published_result(
    canonical_path: str,
    results: list[PublisherResult],
    unusable: list[PublisherResult],
    frames: Frames,
    config: Config,
) -> MultiServerResult:
    status = aggregate_status(results)
    summary = summarise_results(results, status)
    logger.info("Finished {}: {} ({} thumbnails)", canonical_path, summary, frames.count)
    return MultiServerResult(
        canonical_path=canonical_path,
        status=status,
        publishers=results,
        frame_count=frames.count,
        message=with_folder_reasons(with_cut_short_note(summary, status, frames.cut_short_s), unusable),
        slow_path_interval=int(config.thumbnail_interval) if frames.slow_path else None,
        cut_short_s=frames.cut_short_s,
    )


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
    may_wait: bool = False,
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
        may_wait: Raise when another job is making this file's previews, rather than wait here until it is done.

    Returns:
        :class:`MultiServerResult` aggregating per-publisher outcomes.

    Raises:
        FileMustWait: With ``may_wait``, another job is making this file's previews.
    """
    # The line that ties every later log entry back to this dispatch. The checking stage runs this for every file of a
    # scan, most of them already done (4 INFO lines each were 92% of a 12 h log), so its lines are DEBUG; a file it
    # hands to a worker is dispatched again there at INFO.
    log_level = "DEBUG" if check_only else "INFO"
    logger.log(log_level, "Processing previews for {}{}", canonical_path, " (regenerating)" if regenerate else "")
    # Read before the file can be found on another disk: a retry lists the path the job was given.
    waiting_servers = _servers_awaiting_registration(config, canonical_path)

    located = _locate(
        canonical_path,
        registry,
        item_id_by_server=item_id_by_server,
        server_id_filter=server_id_filter,
        stated=source_fingerprint is not None,
        log_level=log_level,
    )
    if isinstance(located, MultiServerResult):
        return located
    canonical_path = located.canonical_path
    if source_fingerprint is None:
        try:
            source_fingerprint = get_source_fingerprint(canonical_path)
        except OSError as exc:
            return MultiServerResult(
                canonical_path=canonical_path,
                status=MultiServerStatus.FAILED,
                message=f"Couldn't read the video file: {exc}",
            )
    video = SourceFile(canonical_path, source_fingerprint, is_bulk_scan(source, config))

    publishers, unusable = _drop_unusable_folders(located.publishers, canonical_path)
    if not publishers:
        return MultiServerResult(
            canonical_path=canonical_path,
            status=MultiServerStatus.FAILED,
            publishers=unusable,
            message=with_folder_reasons(summarise_results(unusable, MultiServerStatus.FAILED), unusable),
        )

    # One memoising resolver for the whole dispatch: without it the freshness check, the reuse probe and the publish
    # loop would each repeat the same Jellyfin lookup (about 30 s cold).
    lookup_errors: dict[str, str] = {}
    resolve_item_id = _make_item_id_resolver(canonical_path, phase_callback=phase_callback, lookup_errors=lookup_errors)

    def report_phase(text: str) -> None:
        if phase_callback:
            phase_callback(text)

    _wake_waiting_servers(publishers, waiting_servers, resolve_item_id, canonical_path)

    # A regenerate skips this. Each output's ``.meta`` note stays until a publish replaces it: an output without a note
    # counts as current, so dropping it early would let a failed or cancelled run pass off the old preview.
    older_server_ids: set[str] = set()
    if not regenerate:
        # A worker runs this same check just before FFmpeg; "Checking" on its card would read as a stuck worker.
        report_phase("Checking existing previews…" if check_only else "Preparing to generate…")
        existing = _check_existing(video, publishers, resolve_item_id, config, log_level)
        older_server_ids = existing.older_server_ids
        if existing.all_current:
            if video.changed():
                return _source_changed_result(canonical_path, unusable)
            return _all_current_result(
                canonical_path,
                existing,
                unusable,
                registry=registry,
                deleted_paths=deleted_paths,
                lookup_errors=lookup_errors,
                waiting_servers=waiting_servers,
            )
    # The only place NEEDS_GENERATION comes from: everything above is the cheap work, everything below needs frames.
    if check_only:
        return MultiServerResult(
            canonical_path=canonical_path,
            status=MultiServerStatus.NEEDS_GENERATION,
            message="Previews are missing or out of date",
        )

    # Older previews are remade from new frames, though each current server's own output is still left alone below.
    new_frames = bool(regenerate) or bool(older_server_ids)
    with held_frame_slot(config, canonical_path, source_fingerprint, cancel_check, may_wait=may_wait) as slot:
        frames: Frames | MultiServerResult | None = None
        if not new_frames:
            frames = slot.cached()
            if frames is not None:
                report_phase("Reusing cached frames")
                logger.info("Reusing cached frames for {} ({} frames, no FFmpeg)", canonical_path, frames.count)
        # With one holder, the check above already found its preview stale: unpacking it would give the old frames.
        if frames is None and not new_frames and len(located.holders) > 1:
            frames = _borrow_frames(slot, video, located.holders, unusable, resolve_item_id, config, report_phase)
        if frames is None:
            frames = extract_frames(
                slot,
                video,
                registry,
                config,
                gpu=gpu,
                gpu_device_path=gpu_device_path,
                progress_callback=progress_callback,
                ffmpeg_threads_override=ffmpeg_threads_override,
                cancel_check=cancel_check,
                pause_check=pause_check,
                phase_callback=phase_callback,
            )
        if isinstance(frames, MultiServerResult):
            return frames
        if (nothing := no_frames_result(frames, video, registry)) is not None:
            return nothing
        clear_failure((Feature.PREVIEWS,), canonical_path)
        if video.changed():
            return _source_changed_result(canonical_path, unusable)
        if frames.origin != CACHE_HIT:
            slot.store(frames.frame_dir, frames.count)

        results = _publish_to_each(
            video,
            publishers,
            frames,
            unusable,
            resolve_item_id,
            keeps_current=lambda server_id: (
                not regenerates(regenerate, server_id) and server_id not in older_server_ids
            ),
            report_phase=report_phase,
            deleted_paths=deleted_paths,
            lookup_errors=lookup_errors,
            waiting_servers=waiting_servers,
        )
        if isinstance(results, MultiServerResult):
            return results
        result = _published_result(canonical_path, results, unusable, frames, config)
        # Once, at the end, so it sees what this dispatch just wrote.
        _clean_up_old_previews(
            canonical_path, deleted_paths, registry, "; the next job for a file in the same folder tries again."
        )
        return result
