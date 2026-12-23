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

import hashlib
import os
import re
import shutil
import time
import unicodedata
from collections.abc import Collection
from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import Enum
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, cast

import requests
from loguru import logger

from ..bif_reader import read_bif_metadata, unpack_bif_to_jpegs
from ..config import resolve_frame_interval
from ..config.paths import expand_path_mapping_candidates
from ..library_health.failures import clear_failure, record_failure
from ..library_health.models import Feature
from ..logging_config import per_file_logger
from ..markers.external_ids import ids_from_path, is_extra
from ..markers.fs import gone_from_disk
from ..markers.job_log import clock
from ..markers.missing import disk_roots, library_folders
from ..markers.ownership import only_in_photo_libraries
from ..nodes import executor, remote_ops
from ..output import BifBundle, EmbyBifAdapter, JellyfinTrickplayAdapter, PlexBundleAdapter
from ..output.base import OutputAdapter
from ..output.journal import (
    clear_meta,
    describe_source_change,
    outputs_fresh_for_source,
    outputs_have_content,
    outputs_older,
    write_meta,
)
from ..output.plex_hash import SourceFileChangedError, SourceFingerprint, get_source_fingerprint, same_source
from ..results_versions.registry import PREVIEWS_VERSION
from ..servers.base import LibraryNotYetIndexedError, MediaServer, ServerConfig, ServerType
from ..servers.ownership import find_library_matches
from ..servers.plex_scheduled_jobs import (
    cached_settings,
    chapter_thumbnails_on,
    held_jobs,
    job_names,
    window_open,
    window_text,
)
from ..utils import JOB_CONTINUES
from . import plex_held_rereads
from .frame_cache import get_frame_cache
from .generator import (
    FALLBACK_CODEC,
    NO_DECODER_SUMMARY,
    CancellationError,
    CodecNotSupportedError,
    WorkingFolderError,
    _clean_output_images,
    _cleanup_temp_directory,
    generate_images,
    gpu_fallback_announcement,
    working_folder_failure,
)
from .plex_refresh import enqueue_plex_refresh, plex_refresh_asked, wait_for_plex_refresh

if TYPE_CHECKING:
    from collections.abc import Callable

    from ..config import Config
    from ..servers.plex import PlexServer
    from ..servers.registry import ServerRegistry


class PublisherStatus(str, Enum):
    """Per-publisher outcome categories."""

    PUBLISHED = "published"
    PUBLISHED_PENDING_REGISTRATION = "published_pending_registration"
    PUBLISHED_PENDING_CHAPTERS = "published_pending_chapters"
    PUBLISHED_CHAPTERS_FAILED = "published_chapters_failed"
    SKIPPED_NOT_INDEXED = "skipped_not_indexed"
    SKIPPED_NOT_IN_LIBRARY = "skipped_not_in_library"
    SKIPPED_OUTPUT_EXISTS = "skipped_output_exists"
    FAILED = "failed"


class MultiServerStatus(str, Enum):
    """Aggregate outcome for a single canonical-path processing call."""

    PUBLISHED = "published"  # at least one publisher actually wrote new output
    SKIPPED = "skipped"  # owners exist but every one was skipped (output already on disk)
    SKIPPED_NOT_INDEXED = "skipped_not_indexed"  # owners exist but every one was waiting on the server's index
    SKIPPED_FILE_NOT_FOUND = "skipped_file_not_found"  # source file missing on disk (retryable — usually mid-copy)
    # Replaced by a newer file in its folder, or in the same folder under another folder of the file's library
    # (terminal, no retry).
    SKIPPED_SOURCE_GONE = "skipped_source_gone"
    NO_OWNERS = "no_owners"  # no enabled library covers the path
    FAILED = "failed"  # generation or every publisher failed
    NO_FRAMES = "no_frames"  # FFmpeg produced 0 frames (unrecoverable)
    # Returned ONLY by check_only=True calls: every pre-FFmpeg step ran and
    # the item genuinely needs frame extraction. Lets the orchestrator's
    # high-concurrency scan phase decide whether to spend a generation permit
    # without ever crossing the FFmpeg boundary itself. A real (check_only=
    # False) call never returns this — it would just generate.
    NEEDS_GENERATION = "needs_generation"


@dataclass
class PublisherResult:
    """Outcome of a single (server, adapter) publish attempt.

    ``frame_source`` records where the frames used by this publisher came
    from — independent of the publish ``status``. The Job UI surfaces this
    so users can tell whether one webhook was reused across multiple
    servers ("cache_hit") or whether the publisher's own output was
    already on disk ("output_existed") or whether FFmpeg actually ran
    just for this dispatch ("extracted").
    """

    server_id: str
    server_name: str
    adapter_name: str
    status: PublisherStatus
    output_paths: list[Path] = field(default_factory=list)
    message: str = ""
    frame_source: str = "extracted"  # one of: "extracted", "cache_hit", "output_existed"
    artifacts: dict = field(default_factory=dict)
    plex_refresh_requested: bool = False


@dataclass
class MultiServerResult:
    """Aggregate outcome of :func:`process_canonical_path`."""

    canonical_path: str
    status: MultiServerStatus
    publishers: list[PublisherResult] = field(default_factory=list)
    frame_count: int = 0
    message: str = ""
    # The thumbnail interval (seconds) when this file's snapshot frames were too far apart for the fast path and it was
    # fully decoded (slower); None when it took the fast path or no frames were extracted.
    slow_path_interval: int | None = None
    # Seconds into the file where its video really ends, when it stops well before the runtime it states; None otherwise.
    cut_short_s: float | None = None

    @property
    def published_count(self) -> int:
        return sum(1 for p in self.publishers if p.status in _PUBLISHED_LIKE_STATUSES)


_PUBLISHED_LIKE_STATUSES: frozenset[PublisherStatus] = frozenset(
    {
        PublisherStatus.PUBLISHED,
        # PENDING_REGISTRATION means tiles/sidecar landed on disk; only
        # the server-side "register this trickplay row" step is deferred
        # to a retry. From the user's "did the file generate?" angle it
        # counts as published.
        PublisherStatus.PUBLISHED_PENDING_REGISTRATION,
        PublisherStatus.PUBLISHED_PENDING_CHAPTERS,
        PublisherStatus.PUBLISHED_CHAPTERS_FAILED,
    }
)


# Extensions that are never a source video. The orphan sweep treats every other file in a folder as live
# media, so a format missing from a video allow-list can never get its sidecars deleted.
_NON_MEDIA_EXTS: frozenset[str] = frozenset(
    {
        ".bif", ".meta", ".tmp", ".part", ".nfo", ".jpg", ".jpeg", ".png", ".webp", ".gif", ".srt", ".ass",
        ".ssa", ".sub", ".idx", ".vtt", ".sup", ".smi", ".lrc", ".xml", ".txt", ".json", ".db", ".edl", ".mka",
    }
)  # fmt: skip

# Video extensions the missing-source rebind scan looks at.
_VIDEO_EXTS: frozenset[str] = frozenset(
    {".mkv", ".mp4", ".m4v", ".mov", ".avi", ".ts", ".m2ts", ".wmv", ".webm", ".mpg", ".mpeg"}
)

# Library kinds that hold movies: Plex's section METADATA_TYPE and Emby/Jellyfin's CollectionType.
MOVIE_LIBRARY_KINDS: frozenset[str] = frozenset({"movie", "movies"})
_MOVIE_LIBRARY_KINDS = MOVIE_LIBRARY_KINDS


def _adapter_name(server_config: ServerConfig) -> str:
    """The server's preview format: ``output.adapter``, else the default for its server type."""
    adapter_name = str((server_config.output or {}).get("adapter") or "").strip().lower()
    return adapter_name or {
        ServerType.PLEX: "plex_bundle",
        ServerType.EMBY: "emby_sidecar",
        ServerType.JELLYFIN: "jellyfin_trickplay",
    }.get(server_config.type, "")


def _emby_sidecar_sizes(registry: ServerRegistry) -> frozenset[tuple[int, int]]:
    """``(width, interval)`` of every configured server writing Emby sidecars, enabled or not: no publish may delete
    a sidecar another of them writes."""
    sizes: set[tuple[int, int]] = set()
    for cfg in registry.configs():
        if _adapter_name(cfg) != "emby_sidecar":
            continue
        output = cfg.output or {}
        try:
            sizes.add((int(output.get("width") or 320), resolve_frame_interval(output)))
        except (TypeError, ValueError):
            logger.debug("Emby server {!r} has an unreadable preview width {!r}", cfg.name, output.get("width"))
    return frozenset(sizes)


def _adapter_for_server(
    server_config: ServerConfig, emby_sizes: frozenset[tuple[int, int]] = frozenset()
) -> OutputAdapter | None:
    """Construct the right :class:`OutputAdapter` for a server's settings.

    The adapter type is taken from ``server_config.output.adapter``
    with sensible defaults per server type. Returns ``None`` when the
    requested adapter name is unknown so the caller can skip that
    publisher rather than crashing the whole batch.

    Args:
        server_config: The server's settings.
        emby_sizes: From :func:`_emby_sidecar_sizes`, for an Emby adapter that publishes.
    """
    output = server_config.output or {}
    adapter_name = _adapter_name(server_config)
    width = int(output.get("width") or 320)
    frame_interval = resolve_frame_interval(output)

    if adapter_name == "plex_bundle":
        plex_config_folder = str(output.get("plex_config_folder") or "")
        if not plex_config_folder:
            logger.warning(
                "Can't write Plex previews for server {!r}: its Plex config folder isn't set. "
                "Set it on the server's Connection tab (the folder that holds 'Media/localhost'). "
                "Other servers are not affected.",
                server_config.name,
            )
            return None
        return PlexBundleAdapter(
            plex_config_folder=plex_config_folder,
            frame_interval=frame_interval,
        )
    if adapter_name == "emby_sidecar":
        return EmbyBifAdapter(width=width, frame_interval=frame_interval, keep_sizes=emby_sizes)
    if adapter_name == "jellyfin_trickplay":
        # ``save_with_media`` defaults true (today's media-adjacent layout).
        # When false, ``jellyfin_config_folder`` is this container's RW mount
        # of the Jellyfin config dir; the adapter then publishes into the
        # off-media data folder and needs the item GUID first.
        save_with_media = bool(output.get("save_with_media", True))
        return JellyfinTrickplayAdapter(
            width=width,
            frame_interval=frame_interval,
            save_with_media=save_with_media,
            jellyfin_config_folder=(str(output.get("jellyfin_config_folder") or "") or None),
        )

    logger.warning(
        "Server {!r} has an unsupported preview format ({!r}), so it is skipped. "
        "Edit the server on the Servers page to fix it.",
        server_config.name,
        adapter_name,
    )
    return None


def _tmp_path_for(canonical_path: str, working_tmp_folder: str) -> str:
    """Return a deterministic per-file tmp directory.

    Hashing the canonical path keeps the directory short and unique
    even when path lengths exceed filesystem limits, and lets the
    frame cache key off the same hash.
    """
    digest = hashlib.sha256(canonical_path.encode("utf-8")).hexdigest()[:16]
    return os.path.join(working_tmp_folder, f"frames-{digest}")


def _is_bulk_scan(source: str | None, config) -> bool:
    """True when Plex's per-part hash may stand in for reading the file (after a name + size match).

    Webhook and path-only dispatches hash the file, since Plex may not have rescanned it yet.
    """
    return not (source or getattr(config, "webhook_source", None) or getattr(config, "webhook_paths", None))


def _writes_beside_media(adapter: OutputAdapter) -> bool:
    """True when the adapter overrides either sidecar cleanup hook."""
    cls = type(adapter)
    return (
        cls.list_orphans_in_folder is not OutputAdapter.list_orphans_in_folder
        or cls.sweep_stale_write_temps is not OutputAdapter.sweep_stale_write_temps
    )


def _adapters_for_cleanup(registry: ServerRegistry) -> list[OutputAdapter]:
    """Return one adapter instance per configured server, for the orphan sweep.

    The cleanup pass needs to know what artifact patterns to look for
    (Jellyfin's ``<basename>.trickplay/``, Emby's ``<basename>-W-I.bif``).
    Reusing :func:`_adapter_for_server` keeps the pattern definition in
    one place — if a future server type adds another sidecar style, the
    sweep picks it up automatically once the adapter implements
    :meth:`OutputAdapter.list_orphans_in_folder`.

    Skips adapters that don't write basename-derived sidecars (Plex's
    bundle BIF lives under the Plex config folder, not next to the
    media). Keeping them would list the media folder on every file —
    a network round trip per item for nothing.
    """
    seen_kinds: set[str] = set()
    adapters: list[OutputAdapter] = []
    for cfg in registry.configs():
        adapter = _adapter_for_server(cfg)
        if adapter is None or not _writes_beside_media(adapter):
            continue
        # Dedupe by adapter class name — multiple Jellyfin servers all
        # share the same artifact layout, so one JellyfinTrickplayAdapter
        # is enough for the sweep.
        if adapter.name in seen_kinds:
            continue
        seen_kinds.add(adapter.name)
        adapters.append(adapter)
    return adapters


def cleanup_orphaned_outputs(
    canonical_path: str,
    *,
    deleted_paths: list[str] | None,
    registry: ServerRegistry,
    config: Config,
) -> list[Path]:
    """Remove orphaned per-media sidecars next to ``canonical_path``.

    Two passes, both idempotent:

    1. **Targeted (webhook-driven).** For each path in ``deleted_paths``
       (typically Radarr/Sonarr's ``deletedFiles[]`` from an upgrade
       event), compute the artifact paths each adapter *would* have
       written for that source basename and remove them if they exist.
       Precise — never touches anything except the named upgrade victim.

    2. **Neighbor sweep (safety net).** Scan ``canonical_path``'s
       parent folder for sibling artifacts (``*.trickplay/``,
       ``*-W-I.bif``) whose source video is no longer present. Catches
       upgrades where the webhook payload didn't carry ``deletedFiles[]``
       (older fork versions, manual renames). Bounded to one folder; no
       recursion.

    Safety:
      * The neighbor sweep is **skipped** if the folder contains no
        media files (``_list_media_files`` skips sidecars). A media folder
        that suddenly has none is most likely a temporarily-unmounted
        volume; deleting all its sidecars would destroy work.
      * Each removal is logged at INFO with the source-missing
        explanation so an operator can audit what was deleted.
      * ``rmtree(ignore_errors=True)`` / ``unlink(missing_ok=True)``
        keeps the function idempotent even when the targeted + sweep
        passes converge on the same path.

    Returns the list of paths actually removed (after deletion). Best-
    effort: per-path errors are logged at warning level but never
    propagate — cleanup must not fail the surrounding job.
    """
    del config  # reserved for future settings (e.g. opt-out flag)

    removed: list[Path] = []
    adapters = _adapters_for_cleanup(registry)
    if not adapters:
        return removed

    media_dir = Path(canonical_path).parent

    # --- Pass 1: targeted webhook-driven removal --------------------
    # Artifacts for ``old_path`` live in ``old_path``'s parent folder —
    # not necessarily the new file's folder. Sonarr cross-season
    # upgrades (Season 1 → Season 2) hit different directories. Always
    # work relative to the OLD path's folder for this pass.
    if deleted_paths:
        # Radarr/Sonarr report paths as they see them; try every locally mapped equivalent.
        mappings = [
            m for cfg in registry.configs() for m in (getattr(cfg, "path_mappings", None) or []) if isinstance(m, dict)
        ]
        candidate_old_paths = [
            candidate
            for deleted in deleted_paths
            if deleted
            for candidate in expand_path_mapping_candidates(deleted, mappings)
        ]
        for old_path in candidate_old_paths:
            # CRITICAL safety guard — skip ``old_path`` if a file still
            # exists at that exact path. Radarr's ``deletedFiles[]`` for
            # an in-place upgrade (same filename, new content) lists the
            # path of the OLD file that was overwritten — but that path
            # now hosts the NEW file. Deleting sidecars for that
            # basename would wipe the previews we just published. The
            # canonical_path equality check below catches the most
            # common case (Radarr's payload echoes movieFile.path);
            # the exists() check covers path-mapping edge cases.
            try:
                if os.path.exists(old_path):
                    logger.debug(
                        "Cleanup: skipping deleted_path {!r} because it still exists on disk "
                        "(in-place upgrade, not a true deletion).",
                        old_path,
                    )
                    continue
            except OSError as exc:
                logger.debug("Cleanup: stat({!r}) failed: {}", old_path, exc)
                continue
            old_folder = Path(old_path).parent
            candidate_basename = Path(old_path).stem
            # Defensive: also skip when candidate_basename collides with
            # canonical_path's basename (covers path-mapping edge cases
            # where the deleted_path is a different mount but resolves
            # to the same file).
            if _name_key(candidate_basename) == _name_key(Path(canonical_path).stem):
                logger.debug(
                    "Cleanup: skipping deleted_path {!r} because its name matches the "
                    "canonical path's name (in-place upgrade).",
                    old_path,
                )
                continue
            try:
                live_basenames_for_targeted = {p.stem for p in _list_media_files(old_folder)}
            except OSError as exc:
                logger.debug("Cleanup: cannot enumerate {} for targeted pass: {}", old_folder, exc)
                continue
            # A season pack hands every deleted path to each file's cleanup, so the name can belong to another
            # episode replaced under a new extension. Its previews are that live file's, maybe just made.
            if _name_key(candidate_basename) in {_name_key(stem) for stem in live_basenames_for_targeted}:
                logger.debug("Cleanup: skipping deleted_path {!r} because a video there has its name.", old_path)
                continue
            for adapter in adapters:
                try:
                    for orphan in adapter.list_orphans_in_folder(old_folder, live_basenames_for_targeted):
                        # Restrict to artifacts whose stem matches the
                        # named deleted basename — protects against
                        # accidentally cleaning unrelated orphans in
                        # this targeted pass (the sweep below handles
                        # those separately).
                        orphan_basename_token = _orphan_source_basename(orphan, adapter)
                        if orphan_basename_token != candidate_basename:
                            continue
                        if _safe_remove(orphan):
                            removed.append(orphan)
                            logger.info(
                                "Cleanup: removed orphan {} (Radarr/Sonarr replaced source {!r})",
                                orphan,
                                old_path,
                            )
                except OSError as exc:
                    logger.warning(
                        "Cleanup: targeted pass failed for {!r} (adapter {}): {}",
                        old_path,
                        adapter.name,
                        exc,
                    )

    # --- Pass 2: neighbor sweep (safety net) ------------------------
    try:
        live_videos = _list_media_files(media_dir)
    except OSError as exc:
        logger.debug("Cleanup: cannot enumerate {} for sweep: {}", media_dir, exc)
        return removed

    if not live_videos:
        # Empty folder — most likely a temporarily-unmounted volume.
        # Skip the sweep so we never wipe sidecars whose source disk
        # just isn't visible right now.
        logger.debug(
            "Cleanup: skipping sweep of {} (no media files visible, possibly a mount problem)",
            media_dir,
        )
        return removed

    live_basenames = {p.stem for p in live_videos}
    live_composed = {unicodedata.normalize("NFC", stem) for stem in live_basenames}
    for adapter in adapters:
        try:
            for temp in adapter.sweep_stale_write_temps(media_dir):
                removed.append(temp)
                logger.info("Cleanup: removed {}, left by an interrupted preview write", temp)
        except OSError as exc:
            logger.warning(
                "Cleanup: sweeping {} for interrupted writes failed (adapter {}): {}", media_dir, adapter.name, exc
            )
        try:
            for orphan in adapter.list_orphans_in_folder(media_dir, live_basenames):
                if orphan in removed:
                    # Already taken out by the targeted pass.
                    continue
                # A Mac or ZFS disk can list the video's name decomposed and its preview's composed.
                if unicodedata.normalize("NFC", _orphan_source_basename(orphan, adapter)) in live_composed:
                    continue
                if _safe_remove(orphan):
                    removed.append(orphan)
                    logger.info(
                        "Cleanup: removed orphan {} (no live source video for that basename)",
                        orphan,
                    )
        except OSError as exc:
            logger.warning(
                "Cleanup: sweep pass failed for {} (adapter {}): {}",
                media_dir,
                adapter.name,
                exc,
            )

    return removed


def _list_media_files(folder: Path) -> list[Path]:
    """Return regular files directly under ``folder`` that could be a source video (no recursion).

    Deny-list on purpose: a file with an unrecognised extension counts as media, so the
    orphan sweep never deletes the sidecars of a video format it has not heard of.
    """
    if not folder.exists():
        return []
    return [p for p in folder.iterdir() if p.is_file() and p.suffix.lower() not in _NON_MEDIA_EXTS]


def _orphan_source_basename(artifact: Path, adapter: OutputAdapter) -> str:
    """Recover the source media basename that ``artifact`` was named after.

    Mirrors each adapter's naming convention so the targeted-cleanup
    pass can verify ``artifact`` actually corresponds to the deleted
    path before removing it. Returns ``""`` when the pattern doesn't
    match — safer than guessing.
    """
    # Jellyfin: ``<basename>.trickplay`` directory. ``Path.stem`` strips
    # the ``.trickplay`` suffix exactly.
    if artifact.suffix == ".trickplay":
        return artifact.stem
    # Emby: ``<basename>-<W>-<I>.bif`` (and ``.bif.meta``). Strip ``.meta``
    # if present, then trim the ``-<W>-<I>`` numeric suffix.
    name = artifact.name
    if name.endswith(".bif.meta"):
        name = name[: -len(".bif.meta")]
    elif name.endswith(".bif"):
        name = name[: -len(".bif")]
    else:
        return ""
    parts = name.rsplit("-", 2)
    if len(parts) != 3 or not parts[1].isdigit() or not parts[2].isdigit():
        return ""
    return parts[0]


def _safe_remove(path: Path) -> bool:
    """Delete ``path`` (file or directory). Return True on success / already-gone."""
    try:
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=False)
        else:
            path.unlink(missing_ok=True)
        return True
    except FileNotFoundError:
        return True
    except (OSError, PermissionError) as exc:
        logger.warning(
            "Cleanup: could not remove {} ({}: {}). Leaving it in place.",
            path,
            type(exc).__name__,
            exc,
        )
        return False


def _resolve_publishers(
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
    emby_sizes: frozenset[tuple[int, int]] | None = None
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
    candidate_ids = list(matched_ids | hinted_ids)

    for sid in candidate_ids:
        server = registry.get(sid)
        if server is None:
            logger.debug(
                "Publisher candidate {} has no live client; skipping",
                sid,
            )
            continue

        cfg = registry.get_config(sid)
        if cfg is None:
            continue

        # Defense in depth: matched_ids is already gated by
        # server_owns_path (which checks enabled), but item_id_hints
        # comes from upstream callers (the webhook router today, others
        # tomorrow) and could otherwise revive a disabled server here.
        if not cfg.enabled:
            logger.debug(
                "Publisher candidate {!r} ({}) is disabled. Skipping it, although a hint named it.",
                cfg.name,
                sid,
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

        if emby_sizes is None:
            emby_sizes = _emby_sidecar_sizes(registry)
        adapter = _adapter_for_server(cfg, emby_sizes)
        if adapter is None:
            continue

        publishers.append((server, adapter, item_id_hints.get(sid)))

    return publishers


def _resolve_item_id_for(server: MediaServer, canonical_path: str, hint: str | None) -> str | None:
    """Get an item id for a server, preferring the dispatcher's hint.

    When the caller (webhook router, scan loop) already knows the
    server's item id we use it directly. Otherwise we ask the server
    via :meth:`MediaServer.resolve_remote_path_to_item_id`; servers
    without a reverse-lookup implementation return ``None``. The resolver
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
    logger.info("Resolving item id for '{}' on {}…", basename, server.name)
    t0 = time.monotonic()
    try:
        result = server.resolve_remote_path_to_item_id(canonical_path)
    except Exception as exc:
        logger.debug(
            "resolve_remote_path_to_item_id failed for {} on {}: {}",
            canonical_path,
            server.name,
            exc,
        )
        return None
    elapsed = time.monotonic() - t0
    if result:
        logger.info("Resolved '{}' on {} → item {} ({:.1f}s)", basename, server.name, result, elapsed)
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


def _jellyfin_plugin_cached_installed(server: MediaServer) -> bool:
    """Return True when the Media Preview Bridge plugin is installed on ``server``.

    Cached on the :class:`JellyfinServer` instance under
    ``_media_preview_bridge_installed``. If the cache is cold (``None``),
    probe once with the plugin's Ping endpoint — that's a ~200 ms HTTP
    round-trip, orders of magnitude cheaper than the 30 s Pass-2
    lookup we're deciding whether to skip. Without this probe, the
    first dispatch after every container restart would miss Mode A
    even when the plugin IS installed, because the registry builds a
    fresh ``JellyfinServer`` per dispatch and the cache never warms.

    Probe failures (server unreachable, plugin not installed) populate
    the cache with ``False`` so subsequent dispatches for the same
    server instance short-circuit immediately.
    """
    cached = getattr(server, "_media_preview_bridge_installed", None)
    if cached is not None:
        return bool(cached)
    # Cold cache — probe now. ``check_plugin_installed`` writes the
    # result to the cache field as a side effect.
    if hasattr(server, "check_plugin_installed"):
        try:
            probe = server.check_plugin_installed()
            return bool(probe.get("installed"))
        except Exception as exc:
            logger.debug(
                "Plugin probe failed for {!r} during dispatch: {}. Assuming no plugin for this dispatch.",
                getattr(server, "name", "?"),
                exc,
            )
    return False


def _make_item_id_resolver(canonical_path: str, phase_callback=None):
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

    def resolve(server: MediaServer, hint: str | None) -> str | None:
        if server.id in cache:
            return cache[server.id]
        if hint:
            cache[server.id] = hint
            return hint

        # Per-vendor lookup policy. See docstring.
        if server.type in (ServerType.PLEX, ServerType.EMBY):
            cache[server.id] = None
            return None
        if server.type is ServerType.JELLYFIN and not _jellyfin_plugin_cached_installed(server):
            cache[server.id] = None
            return None

        # Stamp the worker UI just before the potentially slow lookup;
        # without this the
        # worker card sits on a generic "Working…" the whole time,
        # indistinguishable from a hung thread.
        if phase_callback:
            try:
                phase_callback(f"Resolving item id on {server.name}…")
            except Exception:
                pass
        result = _resolve_item_id_for(server, canonical_path, hint)
        cache[server.id] = result
        return result

    return resolve


def _frame_extraction_key(config: Config) -> tuple[int, int, str]:
    """Return the settings that shape extracted frames, for the frame cache to match on.

    Interval, JPEG quality and tone-map algorithm are the only config values
    ``generate_images`` feeds into FFmpeg that change the JPGs; the scale is
    fixed at 320x240.
    """
    return (config.plex_bif_frame_interval, config.thumbnail_quality, config.tonemap_algorithm)


def _try_reuse_existing_bif(
    publishers: list[tuple[MediaServer, OutputAdapter, str | None]],
    canonical_path: str,
    out_dir: str,
    probe_bundle_factory,
    resolve_item_id,
    frame_interval_ms: int,
) -> int:
    """Unpack the first fresh ``.bif`` we can find from a publisher into ``out_dir``.

    Used by :func:`process_canonical_path` to avoid re-extracting frames
    when one publisher (typically Plex) already has a fresh BIF for this
    canonical path and a sibling publisher (typically Jellyfin trickplay)
    is missing its output. The user's ask: "if all servers selected and
    one has BIF files, reuse them for the others regardless of when it
    was created, as long as the source files are the same."

    "Same" = for Emby, ``outputs_fresh_for_source`` returns True: it checks
    the ``.meta`` sidecar's source size/mtime fingerprint, so a re-encoded
    source file invalidates the reuse path correctly. A Plex bundle needs no
    note: its path is computed from the file's own content hash (not Plex's
    stored hash, which is stale after a same-size replacement until Plex
    rescans), so a BIF there was made from this content. The BIF must also
    have been made at the current interval: Plex's ``index-sd.bif`` path
    doesn't encode it, so after an interval change the old BIF still looks
    fresh. Its header interval is the only record; quality and tone map
    aren't recorded, so those are accepted as-is.

    Args:
        publishers: ``[(server, adapter, item_id_hint), ...]`` from the
            normal publisher resolution step.
        canonical_path: The source media file we're trying to publish.
        out_dir: Frame-cache slot to unpack into; its JPEGs are removed first.
        probe_bundle_factory: Zero-arg callable returning a placeholder
            :class:`BifBundle` for ``compute_output_paths`` (the Plex bundle
            path reads the canonical_path and, for bulk scans, the server hash).
        resolve_item_id: Per-dispatch memoising resolver from
            :func:`_make_item_id_resolver` so repeated calls across
            sub-phases don't re-burn slow Jellyfin Pass 2 enumerations.
        frame_interval_ms: Interval the frames must have been taken at. A BIF
            whose header says otherwise is skipped.

    Returns:
        Frame count when a reusable BIF was found and unpacked. Zero when
        no publisher exposed a fresh BIF — the caller falls through to
        FFmpeg extraction.
    """
    for server, adapter, item_id_hint in publishers:
        # Only publishers that actually emit a ``.bif`` path can supply a
        # BIF to reuse. That's Plex (bundle-hash BIF) and Emby (sidecar
        # BIF). Jellyfin emits tile sheets, not BIFs — its
        # compute_output_paths returns a ``.jpg`` sheet path that the
        # ``endswith(".bif")`` check below would reject anyway. Skip
        # here explicitly to avoid burning a (potentially expensive)
        # item-id lookup on a publisher that can't contribute.
        if isinstance(adapter, JellyfinTrickplayAdapter):
            continue
        try:
            item_id = resolve_item_id(server, item_id_hint)
            probe = probe_bundle_factory()
            if adapter.content_addressed:
                probe = replace(probe, trust_server_hash=False)
            paths = adapter.compute_output_paths(probe, server, item_id)
        except Exception as exc:
            logger.debug(
                "BIF reuse: compute_output_paths failed for {}/{} ({}: {}); skipping this publisher.",
                server.name,
                adapter.name,
                type(exc).__name__,
                exc,
            )
            continue
        if not paths:
            continue
        for candidate in paths:
            candidate_str = str(candidate)
            if not candidate_str.endswith(".bif"):
                continue
            if not os.path.isfile(candidate_str):
                continue
            if not _outputs_fresh(adapter, [candidate], canonical_path, require_source_fingerprint=True):
                # The BIF exists but the source has changed since it was
                # written — using these stale frames would give the user
                # previews from the *previous* version of the file. Pass.
                continue
            try:
                bif_metadata = read_bif_metadata(candidate_str)
            except Exception as exc:
                logger.warning(
                    "BIF reuse: could not read the header of {} ({}: {}); falling back to FFmpeg.",
                    candidate_str,
                    type(exc).__name__,
                    exc,
                )
                continue
            # The header's own field, as this app writes it: a BIF another writer left at 0 there never matches.
            if bif_metadata.header_interval_ms != frame_interval_ms:
                if bif_metadata.header_interval_ms == 0:
                    why = (
                        f"another program made it (a frame every {bif_metadata.frame_interval_ms} ms, such as Plex's "
                        "own previews), so its picture size and quality are unknown"
                    )
                else:
                    why = (
                        f"it has a frame every {bif_metadata.header_interval_ms} ms, but the current setting is "
                        f"every {frame_interval_ms} ms"
                    )
                logger.info("BIF reuse: skipping {} (server={}): {}.", candidate_str, server.name, why)
                continue
            try:
                os.makedirs(out_dir, exist_ok=True)
                # BIF writers pack every .jpg in the folder: frames a stopped run or a failed unpack left would follow.
                _clean_output_images(out_dir)
                count = unpack_bif_to_jpegs(candidate_str, out_dir)
            except Exception as exc:
                logger.warning(
                    "BIF reuse: failed to unpack {} ({}: {}); falling back to FFmpeg.",
                    candidate_str,
                    type(exc).__name__,
                    exc,
                )
                continue
            if count > 0:
                logger.info(
                    "BIF reuse: unpacked {} frame(s) from {} (server={}) for {}",
                    count,
                    candidate_str,
                    server.name,
                    canonical_path,
                )
                return count
    return 0


def _missing_on_disk_message(canonical_path: str, sibling_candidates: list[str]) -> str:
    """Build the operator-facing "missing on disk" warning.

    Pure string builder so the wording — including the list of sibling
    mounts actually probed and the mount-problem hint — is unit-testable
    without the full ``process_canonical_path`` harness. When sibling
    mounts were probed and none held the file, that's the signal the
    media volume may not be mounted in this container rather than a path
    typo.

    The advice covers both ways a path gets here, because this function isn't told which: a webhook's new download
    (often still copying) and a scan's listing (the server still names a file that was deleted or moved).
    """
    base = (
        f"Source video file is missing on disk: {canonical_path}. "
        "Either it is still being copied (a new download can be announced before its copy finishes), or "
        "it was deleted or moved and the server still lists it. The server drops it after its own "
        "library scan (Plex: once its trash is emptied)."
    )
    if sibling_candidates:
        base += (
            f" Also checked {len(sibling_candidates)} sibling mount(s), and none held the file: "
            f"{', '.join(sibling_candidates)}. If the file is on the host, the "
            "media volume may not be mounted inside this container (stale bind-mount or unmounted NFS)."
        )
    else:
        base += (
            " If the file is supposed to be there, check that the media volume is mounted inside "
            "this container and the server's Path mappings tab."
        )
    return base


def _probe_sibling_mounts(canonical_path: str, registry) -> tuple[str | None, list[str]]:
    """Find an existing copy of ``canonical_path`` on a SIBLING local mount.

    Plex's indexed path can drift from disk reality when a post-import
    script (Sonarr/Radarr) moves a file between disks that share a
    logical webhook prefix. Plex still serves the stale path; dispatch
    lands on the wrong mount and ``os.path.isfile`` lies-by-omission.

    Strategy: gather every ``local_prefix`` configured across every
    enabled server's ``path_mappings``. Find which prefix matches the
    current canonical_path; everything else is a sibling. Try the same
    trailing path under each sibling. Return the first one whose file
    actually exists on disk, or ``None`` if no sibling holds it.

    Returns ``(rebound_path, tried)`` where ``rebound_path`` is the live
    sibling location (or ``None``) and ``tried`` is the ordered list of
    sibling paths actually stat'd — the caller folds that into the
    "missing on disk" warning so the operator can see every disk was
    probed (the stale-bind-mount signature). Both are empty/``None`` for
    the single-mount case or when the path sits under no known prefix.
    """
    try:
        configs = list(registry.configs())
    except Exception:
        return None, []

    # Collect every distinct local_prefix across all enabled servers
    # that has a non-empty value. Sort longest-first so a match against
    # /disk3 wins over /disk (otherwise the trailing "3" would
    # remain in the suffix).
    prefixes: set[str] = set()
    for cfg in configs:
        if not getattr(cfg, "enabled", True):
            continue
        for entry in getattr(cfg, "path_mappings", None) or []:
            if not isinstance(entry, dict):
                continue
            local = (entry.get("local_prefix") or "").rstrip("/")
            if local:
                prefixes.add(local)
    if len(prefixes) < 2:
        return None, []  # No siblings to probe.

    sorted_prefixes = sorted(prefixes, key=len, reverse=True)
    matched_prefix: str | None = None
    suffix: str | None = None
    for p in sorted_prefixes:
        if canonical_path == p or canonical_path.startswith(p + "/"):
            matched_prefix = p
            suffix = canonical_path[len(p) :]
            break
    if matched_prefix is None or suffix is None:
        return None, []

    tried: list[str] = []
    for sibling in sorted_prefixes:
        if sibling == matched_prefix:
            continue
        candidate = sibling + suffix
        tried.append(candidate)
        try:
            if os.path.isfile(candidate):
                logger.debug("Sibling-mount probe: {} found at sibling mount {}", canonical_path, candidate)
                return candidate, tried
        except OSError:
            continue
    logger.debug(
        "Sibling-mount probe for {}: none of the {} sibling mount(s) held the file ({})",
        canonical_path,
        len(tried),
        ", ".join(tried),
    )
    return None, tried


# A full air date; a bare year or a partial date never matches. Valid month/day only, so a build number doesn't pass.
_AIR_DATE_RE = re.compile(r"(?<!\d)(\d{4})[-._](0[1-9]|1[0-2])[-._](0[1-9]|[12]\d|3[01])(?!\d)")


def _entry_mtime(entry: os.DirEntry) -> float:
    try:
        return entry.stat().st_mtime
    except OSError:
        return 0.0


def _name_key(name: str) -> str:
    return unicodedata.normalize("NFC", name).casefold()


def _in_movie_library(canonical_path: str, configs: list[ServerConfig]) -> bool:
    """Whether every library holding ``canonical_path`` is a movie library (unknown kinds count as not)."""
    kind_by_library = {(cfg.id, lib.id): (lib.kind or "").lower() for cfg in configs for lib in cfg.libraries}
    kinds = {
        kind_by_library.get((m.server_id, m.library_id), "") for m in find_library_matches(canonical_path, configs)
    }
    return bool(kinds) and kinds <= _MOVIE_LIBRARY_KINDS


def _air_date(file_name: str) -> tuple[str, str, str] | None:
    """The (year, month, day) of the first full YYYY-MM-DD date in a file name (``.`` and ``_`` also split it)."""
    match = _AIR_DATE_RE.search(file_name)
    return match.groups() if match else None  # type: ignore[return-value]


def _date_title(file_name: str) -> str:
    """The episode title after the air date, lowercase alphanumerics only (``""`` when the name has none).

    Quality tags start at the first ``[``; without any, a trailing ``-GROUP`` is dropped.
    """
    stem = os.path.splitext(file_name)[0]
    match = _AIR_DATE_RE.search(stem)
    if match is None:
        return ""
    rest = stem[match.end() :]
    if "[" in rest:
        rest = rest.split("[", 1)[0]
    else:
        rest = re.sub(r"-[^-\s]+$", "", rest)
    return re.sub(r"[^a-z0-9]", "", rest.lower())


def _same_dated_episode(name: str, air_date: tuple[str, str, str], videos: list[os.DirEntry]) -> list[os.DirEntry]:
    """Other videos that are the same dated episode: same date and title, since a sports night has several events."""
    dated = [entry for entry in videos if _air_date(entry.name) == air_date]
    title = _date_title(name)
    if title:
        return [entry for entry in dated if _date_title(entry.name) == title]
    return dated if len(dated) == 1 and not _date_title(dated[0].name) else []


_SEASON_FOLDER_RE = re.compile(r"^(season\s*\d+|specials?)$", re.IGNORECASE)
_MAX_SEASON_SUBFOLDERS = 50


def _episode_search_folders(folder: str, library_roots: Collection[str]) -> list[str]:
    """The folders a replacement episode can sit in: the file's own, then one level of its neighbours.

    A season folder adds its parent (the series folder); any other folder adds its season subfolders (at most
    ``_MAX_SEASON_SUBFOLDERS``). Never a library folder or anything above it: the next folders there hold other shows.
    """
    roots = {root.rstrip("/") for root in library_roots if root}
    folders = [folder]
    if folder.rstrip("/") in roots:
        return folders
    if _SEASON_FOLDER_RE.match(os.path.basename(folder)):
        parent = os.path.dirname(folder)
        if parent.rstrip("/") not in roots and any(parent.startswith(root + "/") for root in roots):
            folders.append(parent)
        return folders
    try:
        with os.scandir(folder) as entries:
            seasons = [
                entry.path
                for entry in entries
                if _SEASON_FOLDER_RE.match(entry.name) and entry.is_dir(follow_symlinks=False)
            ]
    except OSError:
        return folders
    folders.extend(sorted(seasons)[:_MAX_SEASON_SUBFOLDERS])
    return folders


_EPISODE_TOKEN_RE = re.compile(r"(?<![a-z0-9])s\d{1,4}e\d{1,4}(?![0-9])", re.IGNORECASE)


def _show_title_key(file_name: str) -> str:
    """The letters and digits of the title before the SxxEyy token or, in a dated name, the air date, case folded.

    ``""`` when the name has neither.
    """
    stem = os.path.splitext(file_name)[0]
    marker = _EPISODE_TOKEN_RE.search(stem) or _AIR_DATE_RE.search(stem)
    head = stem[: marker.start()] if marker else ""
    return re.sub(r"[\W_]+", "", _name_key(head))


def _scan_videos(folder: str, missing_key: str) -> list[os.DirEntry] | None:
    """The video files of a folder, or ``None`` when one is the missing file under another spelling or it can't be read."""
    videos: list[os.DirEntry] = []
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                if _name_key(entry.name) == missing_key:
                    return None
                if os.path.splitext(entry.name)[1].lower() in _VIDEO_EXTS and entry.is_file():
                    videos.append(entry)
    except OSError:
        return None
    return videos


def _replacement_video(canonical_path: str, *, movie_library: bool, library_roots: Collection[str] = ()) -> str | None:
    """Name the video that took a missing file's place, or ``None`` when there's no clear one.

    Outside a movie library a replacement is another video of the same SxxEyy (the newest, when there are several).
    A name without one but with a full air date (a daily show) matches another video with the same date and the same
    title after it (several events can share a date); with no title on either side, the one other video of that date.
    A bare year or anime absolute numbering can't be matched, since the video next to it is usually another episode.
    It is looked for in the file's own folder first, then one level out (``_episode_search_folders``): an import can
    land in the series folder instead of the season folder, or the reverse.
    In a movie library it's the one other feature video in the movie's folder; extras
    don't count, and several candidates are too ambiguous to call. A file whose name matches the missing one after
    Unicode normalisation and case folding is the same file under another spelling of its name, not a replacement.

    Args:
        canonical_path: The missing file's local path; its folder exists.
        movie_library: The file is in a movie library.
        library_roots: The local folders of the libraries holding the file; the search never reaches them or above.

    Returns:
        The replacement's file name, or ``None``.
    """
    folder, name = os.path.split(canonical_path)
    missing_key = _name_key(name)
    videos = _scan_videos(folder, missing_key)
    if videos is None:
        return None
    if movie_library:
        features = [entry for entry in videos if not is_extra(entry.path)]
        return features[0].name if len(features) == 1 and not is_extra(canonical_path) else None
    ids = ids_from_path(canonical_path)
    air_date = None if ids.is_episode else _air_date(name)
    if not ids.is_episode and air_date is None:
        return None
    show_key = _show_title_key(name)
    for search_folder in _episode_search_folders(folder, library_roots):
        if search_folder == folder:
            found = videos
        else:
            # A neighbouring folder may hold other shows' files and extras: only the same show's episodes count.
            found = [
                entry
                for entry in _scan_videos(search_folder, missing_key) or []
                if not is_extra(entry.path) and _show_title_key(entry.name) == show_key
            ]
        if not found:
            continue
        if ids.is_episode:
            same_episode = [
                entry
                for entry in found
                if (other := ids_from_path(entry.path)).is_episode
                and (other.season, other.episode) == (ids.season, ids.episode)
            ]
        else:
            same_episode = _same_dated_episode(name, air_date, found)  # type: ignore[arg-type]
        if same_episode:
            return max(same_episode, key=_entry_mtime).name
    return None


def _same_file_on_other_library_folders(canonical_path: str, configs: list[ServerConfig]) -> list[str]:
    """Where else a file of a library with several folders could sit: the same relative path under each other folder
    of every library holding it (a library spread over several disks), each once."""
    paths: list[str] = []
    for folders in library_folders(configs):
        local_folders = [folder for folder, _mapping_root in folders if folder]
        for folder in local_folders:
            if canonical_path.startswith(folder + "/"):
                tail = canonical_path[len(folder) :]
                paths.extend(other + tail for other in local_folders if other != folder)
    return list(dict.fromkeys(paths))


def source_replaced_reason(canonical_path: str, registry: ServerRegistry) -> str | None:
    """Say which newer file replaced a missing source file, or ``None`` when it may still turn up.

    A webhook can name a file that's already been replaced: Sonarr or Radarr importing the same episode or movie again
    under a new name deletes the old file, and no retry can find it. Previews and Intro & Credits (``markers.pipeline``)
    both end such a file on this answer. Only a replacement sitting in the file's own folder counts, or in that same
    folder under another folder of the file's library (a library spread over several disks: the import can land on any
    of them), and only while the library's disk looks plainly mounted: ``gone_from_disk`` with the path mapping and
    library folders as roots says "not gone" when one of them is missing, empty or unreadable (a stale bind mount shows
    an empty underlay), and when the file sits directly in one. A missing folder is never taken as a deletion: a union
    filesystem that lost a disk looks exactly the same. The file's own disk has to pass that check before any other is
    looked at, and another disk that fails it is skipped: it says nothing either way.

    Args:
        canonical_path: The local path that isn't on disk.
        registry: The server registry, for the libraries' folders and kinds.

    Returns:
        ``"Skipped: replaced by a newer file (<name>)"``, or ``None`` (keep retrying).
    """
    if os.path.normpath(canonical_path) != canonical_path:
        return None
    try:
        configs = registry.configs()
        candidates = [canonical_path, *_same_file_on_other_library_folders(canonical_path, configs)]
        roots = {path: disk_roots(path, configs) for path in candidates}
        library_roots = [folder for folders in library_folders(configs) for folder, _mapping_root in folders if folder]
    except Exception as exc:
        logger.debug("Couldn't read the library folders for {}: {}", canonical_path, exc)
        return None
    for path in candidates:
        if not roots[path] or not gone_from_disk([path], roots={path: roots[path]}, trust_roots=True):
            if path == canonical_path:
                return None
            continue
        if not os.path.isdir(os.path.dirname(path)):
            continue
        replacement = _replacement_video(
            path, movie_library=_in_movie_library(canonical_path, configs), library_roots=library_roots
        )
        if replacement:
            return f"Skipped: replaced by a newer file ({replacement})"
    return None


def _source_missing_result(
    canonical_path: str, registry: ServerRegistry, sibling_candidates: list[str]
) -> MultiServerResult:
    """The outcome of a source file that isn't on disk, whenever that's found out (the up-front check, or FFmpeg
    reaching for a file that went away after it).

    Args:
        canonical_path: The local path that isn't on disk.
        registry: The server registry (``source_replaced_reason``).
        sibling_candidates: The sibling-mount paths already checked for the file, for the warning.

    Returns:
        ``SKIPPED_SOURCE_GONE`` when a newer file replaced it (no retry), else the retryable
        ``SKIPPED_FILE_NOT_FOUND``.
    """
    replaced_reason = source_replaced_reason(canonical_path, registry)
    if replaced_reason is not None:
        logger.info(
            "Source file {} is no longer on disk and a newer file took its place ({}); skipping without a retry. "
            "The newer file gets its own preview from its own webhook or the next scan.",
            canonical_path,
            replaced_reason.removeprefix("Skipped: "),
        )
        return MultiServerResult(
            canonical_path=canonical_path,
            status=MultiServerStatus.SKIPPED_SOURCE_GONE,
            message=replaced_reason,
        )
    logger.warning(_missing_on_disk_message(canonical_path, sibling_candidates))
    # SKIPPED_FILE_NOT_FOUND (not FAILED) so the webhook-retry path
    # in job_runner picks it up and reschedules — webhooks fire at
    # download-START in many *arrs, so a "file missing" right now
    # is usually "still copying", which the retry backoff (1m, 2m,
    # 5m, …) is exactly designed to wait through.
    return MultiServerResult(
        canonical_path=canonical_path,
        status=MultiServerStatus.SKIPPED_FILE_NOT_FOUND,
        message=f"Source file not found: {canonical_path}",
    )


def with_cut_short_note(message: str, status: MultiServerStatus, cut_short_s: float | None) -> str:
    """Add where a cut-short file ends to a published result's message; any other result is returned as it is."""
    if cut_short_s is None or status is not MultiServerStatus.PUBLISHED:
        return message
    note = f"The file looks cut short at {clock(int(cut_short_s * 1000))}; the preview covers only that part."
    return f"{message}. {note}" if message else note


def _summarise_results(results: list[PublisherResult], status: MultiServerStatus) -> str:
    """Build a user-facing one-liner describing what happened across servers.

    Replaces the old "N of M publisher(s) succeeded" wording, which (a)
    leaked the internal "publisher" term into UIs that talk about
    "servers" everywhere else, and (b) read as failure for skipped
    outcomes (a file already on disk would render as "0 of 1 succeeded"
    in the file's Details column, which users mistook for an error).
    """
    if not results:
        return ""
    n = len(results)
    word = "server" if n == 1 else "servers"
    if status is MultiServerStatus.PUBLISHED:
        published = sum(1 for r in results if r.status in _PUBLISHED_LIKE_STATUSES)
        if published == n:
            return f"Published to {n} {word}"
        return f"Published to {published} of {n} {word}"
    if status is MultiServerStatus.SKIPPED:
        return f"Already up to date on {n} {word}"
    if status is MultiServerStatus.SKIPPED_NOT_INDEXED:
        # "Indexing" was misleading — Plex DOES know the file exists, it just
        # hasn't completed the deeper media analysis pass that produces the
        # bundle hash we need to write the BIF to. Reword so the diagnosis
        # points at the right thing.
        return f"Waiting for {n} {word} to scan and analyze the file"
    if status is MultiServerStatus.SKIPPED_FILE_NOT_FOUND:
        return "Source file missing on disk. It will be retried."
    if status is MultiServerStatus.FAILED:
        return f"Failed on {n} {word}"
    if status is MultiServerStatus.NO_FRAMES:
        return "FFmpeg produced no frames"
    if status is MultiServerStatus.NO_OWNERS:
        return "No server owns this path"
    return ""


def _server_needs_item_registration(server: MediaServer) -> bool:
    """Return True when ``server`` MUST resolve an item id to fully publish.

    Two conditions both need to hold:

    1. The server class overrides :meth:`MediaServer._trigger_item_refresh`
       — i.e. it has a per-item refresh endpoint at all.
    2. The dispatcher's resolver policy will actually attempt to look up
       an item id for this server. ``_make_item_id_resolver`` hard-codes
       ``None`` for Emby unconditionally (Sonarr/Radarr never carry Emby
       ids and the lookup is slow), and for Jellyfin it returns ``None``
       when the Media Preview Bridge plugin isn't installed (the lookup
       costs ~30s cold and buys nothing without the plugin). When the
       resolver is guaranteed to return ``None``, classifying the result
       as ``PUBLISHED_PENDING_REGISTRATION`` creates an unsatisfiable
       retry — the chain runs all 5 attempts and exhausts because the
       id will NEVER resolve.

    Without this, an Emby server would stay ``PUBLISHED_PENDING_REGISTRATION``
    forever (``Emby`` is in the resolver's no-lookup list): the path-based
    ``/Library/Media/Updated`` partial scan works, but the
    ``any(... PENDING_REGISTRATION ...)`` continuation condition would
    keep every retry chain running until it exhausted.

    Plex reads BIFs from disk and does not require per-item registration.
    """
    if type(server)._trigger_item_refresh is MediaServer._trigger_item_refresh:
        return False
    # Mirror the resolver's no-lookup policy in ``_make_item_id_resolver``.
    # Without this guard, Emby (always) and Jellyfin-without-plugin chains
    # exhaust at attempt 5 with no path to terminate.
    if server.type in (ServerType.PLEX, ServerType.EMBY):
        return False
    if server.type is ServerType.JELLYFIN and not _jellyfin_plugin_cached_installed(server):
        return False
    return True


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


def _outputs_fresh(
    adapter: OutputAdapter,
    paths: list[Path],
    canonical_path: str,
    *,
    require_source_fingerprint: bool = False,
) -> bool:
    """Whether ``paths`` already hold current previews for ``canonical_path``.

    A content-addressed output (Plex's bundle) is current wherever it exists with data, because
    its path is a hash of the file's content. Other outputs also need their ``.meta`` note to match.
    """
    if adapter.content_addressed:
        return outputs_have_content(paths)
    return outputs_fresh_for_source(paths, canonical_path, require_source_fingerprint=require_source_fingerprint)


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
    try:
        server.trigger_refresh(item_id=item_id, remote_path=canonical_path, deleted_paths=deleted_paths)
    except Exception as exc:
        logger.debug("trigger_refresh failed for {}: {}", server.name, exc)
    return False


def _publish_one(
    server: MediaServer,
    adapter: OutputAdapter,
    bundle: BifBundle,
    item_id: str | None,
    *,
    skip_if_exists: bool,
    frame_source: str = "extracted",
    deleted_paths: list[str] | None = None,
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
        try:
            server.trigger_refresh(item_id=None, remote_path=bundle.canonical_path)
        except Exception as exc:
            logger.debug("Scan-nudge for not-in-library item failed on {}: {}", server.name, exc)
        return PublisherResult(
            server_id=server.id,
            server_name=server.name,
            adapter_name=adapter.name,
            status=PublisherStatus.SKIPPED_NOT_IN_LIBRARY,
            message=(
                f"This file isn't in {server.name}'s library yet. A scan was requested and it will "
                f"be retried. If it never appears, the file is probably outside every library "
                f"folder of {server.name}."
            ),
            frame_source=frame_source,
        )

    try:
        output_paths = adapter.compute_output_paths(bundle, server, item_id)
        if bundle.source_fingerprint is not None and not same_source(
            get_source_fingerprint(bundle.canonical_path), bundle.source_fingerprint
        ):
            raise SourceFileChangedError("Source file changed while resolving preview output")
    except LibraryNotYetIndexedError as exc:
        return PublisherResult(
            server_id=server.id,
            server_name=server.name,
            adapter_name=adapter.name,
            status=PublisherStatus.SKIPPED_NOT_INDEXED,
            message=str(exc),
            frame_source=frame_source,
        )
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
            message=f"Could not compute output paths: {exc}",
            frame_source=frame_source,
        )

    # Skip when every output exists AND, for outputs that aren't content-addressed, the journal
    # proves the source hasn't changed since the last publish. The journal check guards
    # against the "Sonarr quality upgrade" case: file replaced in place,
    # outputs still on disk, but stale — mtime+size mismatch forces
    # regeneration. A missing note counts as fresh (outputs from before
    # the journal existed); a note that doesn't match falls through to publish.
    if skip_if_exists and output_paths and _outputs_fresh(adapter, output_paths, bundle.canonical_path):
        # Plex is asked to analyze only when it doesn't show previews for the file; ordinary fresh
        # outputs stay silent. Other servers retain their refresh behavior:
        #   (a) duplicate webhook for an already-published file with
        #       item_id known — fire trigger_refresh so the path-based
        #       scan nudge re-runs (an in-place re-encode that left the
        #       outputs on disk but updated the source mtime would
        #       otherwise fall through with no server-side signal).
        #   (b) Emby (or Jellyfin without the plugin) — item_id will
        #       NEVER resolve via the resolver's policy, so we MUST
        #       still fire trigger_refresh for the path-based nudge,
        #       but we MUST NOT classify the result as PENDING
        #       (the retry chain would never be satisfied).
        #   (c) PENDING_REGISTRATION retry on a server where item_id
        #       CAN resolve (Jellyfin-with-plugin) — outputs
        #       are on disk but previous attempt's item_id was None
        #       so the plugin bridge / /Items/{id}/Refresh never
        #       fired. On retry, item_id may now resolve. Fire
        #       trigger_refresh so the registration completes and
        #       the next dispatch rolls over to plain
        #       SKIPPED_OUTPUT_EXISTS.
        refresh_requested = _refresh_after_publish(
            server,
            item_id,
            bundle.canonical_path,
            deleted_paths,
        )
        if item_id is None and _server_needs_item_registration(server):
            # Registration still didn't fire — re-arm the retry so
            # we try once the server indexes the file. Only reachable
            # for Jellyfin-with-plugin; other publishers need no registration.
            return PublisherResult(
                server_id=server.id,
                server_name=server.name,
                adapter_name=adapter.name,
                status=PublisherStatus.PUBLISHED_PENDING_REGISTRATION,
                output_paths=output_paths,
                message=(
                    f"Output already on disk for {server.name}, but the server hasn't indexed "
                    f"this file yet. Will retry to register the trickplay row."
                ),
                frame_source="output_existed",
            )
        return PublisherResult(
            server_id=server.id,
            server_name=server.name,
            adapter_name=adapter.name,
            status=PublisherStatus.SKIPPED_OUTPUT_EXISTS,
            output_paths=output_paths,
            message="Output already exists (source unchanged)",
            frame_source="output_existed",
            plex_refresh_requested=refresh_requested,
        )

    if item_id is not None:
        server.refresh_if_file_changed(item_id, bundle.canonical_path)
    replaced_plex_preview = adapter.content_addressed and outputs_have_content(output_paths)
    try:
        adapter.publish(bundle, output_paths, item_id)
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
    else:
        # Stamp the journal so the next webhook for an unchanged source can
        # short-circuit. Best-effort — see ``write_meta``.
        write_meta(
            output_paths,
            bundle.canonical_path,
            publisher=adapter.name,
            source_fingerprint=bundle.source_fingerprint,
        )

    refresh_requested = _refresh_after_publish(server, item_id, bundle.canonical_path, deleted_paths, new_output=True)

    # When the server activates trickplay via per-item API but we
    # didn't have an item_id at publish time, the plugin-bridge /
    # /Items/{id}/Refresh calls were skipped — tiles are on disk but
    # the server's library DB doesn't know about them yet. Mark as
    # PENDING_REGISTRATION so the dispatcher schedules a retry that
    # picks the freshly-indexed item id and fires the registration.
    if item_id is None and _server_needs_item_registration(server):
        return PublisherResult(
            server_id=server.id,
            server_name=server.name,
            adapter_name=adapter.name,
            status=PublisherStatus.PUBLISHED_PENDING_REGISTRATION,
            output_paths=output_paths,
            message=(
                f"Tiles published, waiting for {server.name} to index the file so the "
                f"trickplay row can be registered (will retry)."
            ),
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


def _pin_includes(server_id_filter: str | Collection[str] | None, server_id: str) -> bool:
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


def _process_canonical_path_previews(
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
    regenerate: bool = False,
    use_frame_cache: bool = True,
    schedule_retry_on_not_indexed: bool = True,
    retry_attempt: int = 0,
    server_id_filter: str | Collection[str] | None = None,
    phase_callback=None,
    deleted_paths: list[str] | None = None,
    display_name: str | None = None,
    source: str | None = None,
    originating_job_id: str | None = None,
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
        regenerate: When True, publish even if all output paths already
            exist on disk.
        source_fingerprint: The caller's own recent stat of ``canonical_path``
            (a regular file), which saves stating it again.
        check_only: When True, run every pre-FFmpeg step (publisher
            resolution, source-missing / sibling-mount-rebind probe, the
            all-fresh short-circuit and its ``trigger_refresh`` +
            ``cleanup_orphaned_outputs`` side effects, the regenerate
            meta-clear) exactly as a normal call, then return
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
        "Dispatching {}{}",
        canonical_path,
        " (regenerating)" if regenerate else "",
    )

    publishers = _resolve_publishers(
        canonical_path,
        registry,
        item_id_by_server=item_id_by_server,
    )
    # A job pinned to one server still borrows another server's fresh preview of the same file (#441).
    reuse_sources = publishers
    if server_id_filter:
        # Job/webhook is pinned to a specific server — drop all other publishers
        # so we only publish previews for that server. Avoids the same-named-
        # library ambiguity when both Plex and Emby own the path.
        before = len(publishers)
        publishers = [p for p in publishers if _pin_includes(server_id_filter, p[0].id)]
        if before and not publishers:
            logger.info(
                "{} skipped: this job is limited to {}, which have no Previews library holding it. "
                "Other servers have it, but this job doesn't cover them.",
                canonical_path,
                _pin_label(server_id_filter),
            )
            return MultiServerResult(
                canonical_path=canonical_path,
                status=MultiServerStatus.NO_OWNERS,
                message=f"Pinned server(s) {_pin_label(server_id_filter)} don't own this path",
            )
    if not publishers:
        logger.info(
            "{} isn't in any enabled library, so it is skipped. Enable its library on the server to include it.",
            canonical_path,
        )
        return MultiServerResult(
            canonical_path=canonical_path,
            status=MultiServerStatus.NO_OWNERS,
            message="No enabled library covers this path on any configured server",
        )

    logger.log(
        breadcrumb_level,
        "Owners resolved: {} server(s) for {} → [{}]",
        len(publishers),
        canonical_path,
        ", ".join(f"{srv.name}/{adp.name}" for srv, adp, _ in publishers),
    )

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
                "{} is a folder with no video files (looked for .mkv, .mp4, .avi, .m4v, .ts, .wmv, .mov, .flv, "
                ".webm). Pick a video file, or a folder that holds videos.",
                canonical_path,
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
        rebound_path, sibling_candidates = _probe_sibling_mounts(canonical_path, registry)
        if rebound_path:
            logger.info(
                "{} wasn't at its Plex path, but was found at {}. Plex's path is probably stale (the file moved "
                "between disks after import). Using the path where it is.",
                canonical_path,
                rebound_path,
            )
            canonical_path = rebound_path
            source_fingerprint = None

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
            publishers = _resolve_publishers(
                canonical_path,
                registry,
                item_id_by_server=item_id_by_server,
            )
            if server_id_filter:
                before = len(publishers)
                publishers = [p for p in publishers if _pin_includes(server_id_filter, p[0].id)]
                if before and not publishers:
                    logger.info(
                        "After finding the file on another mount, the pinned server(s) {} no longer own {}. Skipping it.",
                        _pin_label(server_id_filter),
                        canonical_path,
                    )
                    return MultiServerResult(
                        canonical_path=canonical_path,
                        status=MultiServerStatus.NO_OWNERS,
                        message=f"Pinned server(s) {_pin_label(server_id_filter)} don't own the rebound path",
                    )
            if not publishers:
                logger.info(
                    "After finding the file on another mount, no enabled library covers {} on any server. Skipping it.",
                    canonical_path,
                )
                return MultiServerResult(
                    canonical_path=canonical_path,
                    status=MultiServerStatus.NO_OWNERS,
                    message="No enabled library covers the rebound path on any configured server",
                )
            logger.info(
                "Owners re-resolved post-rebind: {} server(s) for {} → [{}]",
                len(publishers),
                canonical_path,
                ", ".join(f"{srv.name}/{adp.name}" for srv, adp, _ in publishers),
            )
        else:
            return _source_missing_result(canonical_path, registry, sibling_candidates)

    if source_fingerprint is None:
        try:
            source_fingerprint = get_source_fingerprint(canonical_path)
        except OSError as exc:
            return MultiServerResult(
                canonical_path=canonical_path,
                status=MultiServerStatus.FAILED,
                message=f"Could not inspect source file: {exc}",
            )

    def _source_changed() -> bool:
        try:
            return not same_source(get_source_fingerprint(canonical_path), source_fingerprint)
        except OSError:
            return True

    def _source_changed_result() -> MultiServerResult:
        return MultiServerResult(
            canonical_path=canonical_path,
            status=MultiServerStatus.FAILED,
            message="Source file changed during processing; publishing stopped. Retry after the file is stable.",
        )

    # Pre-FFmpeg short-circuit: when every owning publisher's outputs
    # already exist AND the journal confirms the source hasn't changed
    # since the last publish, we can skip frame extraction entirely.
    # This handles the "Sonarr fires immediately, Plex's own webhook
    # follows 30 min later" scenario: the cache has expired but the
    # outputs are still on disk and still valid.
    #
    # When ``regenerate=True`` we deliberately bypass this and force a
    # fresh run; we also clear stale ``.meta`` sidecars so the new run
    # writes them rather than running into mismatched fingerprints
    # later. ``compute_output_paths`` may need to read the source file;
    # we tolerate failures here and fall back to the full
    # pipeline rather than spuriously refusing to publish.
    # ``compute_output_paths`` only needs the canonical_path and frame_interval
    # from a BifBundle; the frame_dir/bif_path/dimensions are placeholders for
    # the probe path. Build one helper so the three call-sites below stay in
    # sync (a divergence here previously hid behind copy-pasted dataclass kwargs).
    probe_frame_interval = int(getattr(config, "thumbnail_interval", 10) or 10)
    trust_server_hash = _is_bulk_scan(source, config)

    def _probe_bundle(server_id: str = "") -> BifBundle:
        return BifBundle(
            canonical_path=canonical_path,
            frame_dir=Path(os.devnull),  # unused by compute_output_paths
            bif_path=None,
            frame_interval=probe_frame_interval,
            width=320,
            height=180,
            frame_count=0,
            source_fingerprint=source_fingerprint,
            trust_server_hash=trust_server_hash,
        )

    # Per-dispatch memoiser for server reverse-lookups. Without this,
    # the "all_fresh" check, BIF-reuse probe, and publish loop each
    # re-burn the same Jellyfin Pass-2 enumeration (~30s cold).
    resolve_item_id = _make_item_id_resolver(canonical_path, phase_callback=phase_callback)

    def _phase(text: str) -> None:
        if phase_callback is None:
            return
        try:
            phase_callback(text)
        except Exception:
            pass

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
                paths = adapter.compute_output_paths(_probe_bundle(server.id), server, item_id)
            except Exception:
                all_fresh = False
                break
            if not paths or not _outputs_fresh(adapter, paths, canonical_path):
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
            results: list[PublisherResult] = []
            for server, adapter, item_id, paths in fresh_checks:
                # Mirror ``_publish_one``'s skip-if-exists branch
                # exactly: if the server activates trickplay via per-item
                # API and item_id still hasn't resolved, return
                # PUBLISHED_PENDING_REGISTRATION so the retry queue
                # re-arms. Without this, the fast path on attempt #1 of
                # a PENDING retry would silently return SKIPPED_OUTPUT_EXISTS
                # for every publisher (registration never fires), and
                # the retry chain would mark itself "complete" while
                # Jellyfin still has no trickplay row for the file.
                needs_registration = item_id is None and _server_needs_item_registration(server)
                # Always fire trigger_refresh for servers in the
                # registration tier — when item_id IS now resolved
                # (later retry attempt), this is what completes the
                # plugin-bridge / /Items/{id}/Refresh registration.
                # Cheap and idempotent: per-path nudge is a single POST
                # with no rate limit, /Items/{id}/Refresh is a no-op
                # when the item's metadata is current.
                refresh_requested = False
                if server.type is ServerType.PLEX or _server_needs_item_registration(server) or deleted_paths:
                    refresh_requested = _refresh_after_publish(server, item_id, canonical_path, deleted_paths)
                if needs_registration:
                    results.append(
                        PublisherResult(
                            server_id=server.id,
                            server_name=server.name,
                            adapter_name=adapter.name,
                            status=PublisherStatus.PUBLISHED_PENDING_REGISTRATION,
                            output_paths=paths,
                            message=(
                                f"Output already on disk for {server.name}, but the server hasn't indexed "
                                f"this file yet. Will retry to register the trickplay row."
                            ),
                            frame_source="output_existed",
                            plex_refresh_requested=refresh_requested,
                        )
                    )
                else:
                    results.append(
                        PublisherResult(
                            server_id=server.id,
                            server_name=server.name,
                            adapter_name=adapter.name,
                            status=PublisherStatus.SKIPPED_OUTPUT_EXISTS,
                            output_paths=paths,
                            message="Output already exists (source unchanged)",
                            frame_source="output_existed",
                            plex_refresh_requested=refresh_requested,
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
                        config=config,
                    )
                except Exception as exc:
                    logger.warning(
                        "Orphan cleanup raised an unexpected error on the all-fresh fast path "
                        "for {}: {}. Sidecars from a previous release group may remain on disk.",
                        canonical_path,
                        exc,
                    )
            # Aggregate status: when at least one publisher returned
            # PENDING_REGISTRATION (server hasn't indexed yet), treat
            # the dispatch as PUBLISHED so the retry-scheduling block
            # below re-arms. Otherwise everything is genuinely SKIPPED.
            any_pending = any(r.status is PublisherStatus.PUBLISHED_PENDING_REGISTRATION for r in results)
            fast_status = MultiServerStatus.PUBLISHED if any_pending else MultiServerStatus.SKIPPED
            fast_message = (
                "Tiles already on disk; auto-retry scheduled until the server indexes the file"
                if any_pending
                else "All outputs fresh; FFmpeg skipped"
            )
            # Retry scheduling moved to the job orchestrator
            # (web/routes/job_runner.py) — pending outcomes here are surfaced
            # via the per-file JSONL and the orchestrator spawns ONE retry
            # Job for the whole batch instead of N per-file Timers.
            return MultiServerResult(
                canonical_path=canonical_path,
                status=fast_status,
                publishers=results,
                frame_count=0,
                message=fast_message,
            )
    # Drop stale ``.meta`` sidecars so a partial failure mid-pipeline can't leave a fingerprint that misleads the next
    # short-circuit check. A forced regenerate clears every server's. A redo clears only the older servers' and only
    # when the job is about to rewrite them: a check-only pass that cleared them would leave a server with no note if
    # the job stopped before generating. Best-effort.
    if forced_regenerate or (older_server_ids and not check_only):
        for server, adapter, item_id_hint in publishers:
            if not forced_regenerate and server.id not in older_server_ids:
                continue
            try:
                item_id = resolve_item_id(server, item_id_hint)
                clear_meta(adapter.compute_output_paths(_probe_bundle(server.id), server, item_id))
            except Exception:
                continue

    # check_only boundary: everything above here is the cheap pre-FFmpeg
    # work (resolution, source-missing/sibling-rebind probe, all-fresh
    # short-circuit + its cleanup/refresh side effects, regenerate
    # meta-clear). All terminal outcomes (SKIPPED, PUBLISHED pending,
    # NO_OWNERS, SKIPPED_FILE_NOT_FOUND) have already returned. Reaching
    # here means the item genuinely needs frame extraction — so a
    # check_only caller stops now and reports NEEDS_GENERATION rather than
    # crossing into the heavy FFmpeg path below. This is the ONLY place
    # NEEDS_GENERATION is produced.
    if check_only:
        return MultiServerResult(
            canonical_path=canonical_path,
            status=MultiServerStatus.NEEDS_GENERATION,
            message="Outputs missing or stale; FFmpeg required",
        )

    # Frame cache: when enabled, the second+ webhook for the same file
    # within the cache TTL skips FFmpeg entirely. ``regenerate=True`` skips
    # the cache *read* (it must re-extract) but still shares the same
    # deterministic ``frames-<hash>/`` slot and re-populates it afterwards —
    # only ``use_frame_cache=False`` gets an ad-hoc tmp dir.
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
    extraction_key = _frame_extraction_key(config)
    cache_hit: bool = False
    cleanup_path: str | None = None
    generation_lock = None
    # The extraction and a sibling BIF's unpack empty the cache slot first. Until frames are stored again, an entry left
    # from before (a regenerate skips the lookup) describes frames that are gone, and frames written since have no
    # entry, so a run that stops short drops the entry and the slot folder.
    slot_emptied = False

    # Acquire the per-path lock first (when caching is on) so the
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
    if use_frame_cache:
        generation_lock = cache.generation_lock(canonical_path)
        while not generation_lock.acquire(timeout=0.5):
            if cancel_check and cancel_check():
                raise CancellationError("Cancelled while waiting for another job on the same file")

    try:
        if generation_lock is not None and not regenerate:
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

        if not cache_hit and use_frame_cache and not regenerate and len(reuse_sources) > 1:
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
            recovered = _try_reuse_existing_bif(
                reuse_sources,
                canonical_path,
                unpack_dest,
                _probe_bundle,
                resolve_item_id,
                frame_interval_ms=config.plex_bif_frame_interval * 1000,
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
                    "Reusing frames from an existing preview file for {} ({} frames, no FFmpeg)",
                    canonical_path,
                    frame_count,
                )

        took_slow_path = False
        cut_short_s: float | None = None
        if not cache_hit:
            # Generate into the cache slot (if cache enabled) or an ad-hoc tmp.
            if use_frame_cache:
                tmp_path = str(cache.frame_dir_for(canonical_path))
            else:
                tmp_path = _tmp_path_for(canonical_path, config.working_tmp_folder)
                cleanup_path = tmp_path  # only ad-hoc tmps get auto-cleaned
            os.makedirs(tmp_path, exist_ok=True)
            _phase("Extracting frames with FFmpeg…")
            logger.info("Extracting frames for {}", canonical_path)

        if not cache_hit:
            # Include server context. The dispatcher routes one canonical
            # path through one shared FFmpeg invocation that may serve multiple
            # publishers; the per-publisher follow-up logs already include
            # server.name (line ~685). Here we identify the source config view.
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
            slot_emptied = use_frame_cache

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
                if not os.path.isfile(canonical_path):
                    # The file went away mid-run: no other GPU or CPU can read it, so it isn't a GPU failure.
                    logger.debug("GPU run stopped for {}: the file is no longer on disk ({})", canonical_path, exc)
                    moved_to, sibling_candidates = _probe_sibling_mounts(canonical_path, registry)
                    return _source_missing_result(canonical_path, registry, [] if moved_to else sibling_candidates)
                # Re-raised so the worker sends the file to another GPU or the CPU; not a publisher failure. Worded by the
                # real cause: a stall or an I/O error is the disk's, not a codec the GPU doesn't support.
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
            except Exception as exc:
                if not os.path.isfile(canonical_path):
                    # It passed the up-front check and went away since (an upgrade replacing it mid-run).
                    logger.debug(
                        "Frame extraction stopped for {}: the file is no longer on disk ({}: {})",
                        canonical_path,
                        type(exc).__name__,
                        exc,
                    )
                    moved_to, sibling_candidates = _probe_sibling_mounts(canonical_path, registry)
                    return _source_missing_result(canonical_path, registry, [] if moved_to else sibling_candidates)
                logger.exception(
                    "Could not extract preview frames from {} ({}: {}). "
                    "The file is marked failed. It may be damaged, use an unsupported codec, or hit a crash in "
                    "FFmpeg's hardware acceleration. "
                    + JOB_CONTINUES
                    + " The traceback above shows the failure. If it keeps "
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

            frame_count = 0
            if isinstance(gen_result, tuple) and len(gen_result) >= 2:
                frame_count = int(gen_result[1])
            if frame_count <= 0:
                # Re-derive from disk in case the helper returned a non-tuple.
                try:
                    frame_count = sum(1 for f in os.listdir(tmp_path) if f.lower().endswith(".jpg"))
                except OSError:
                    frame_count = 0
        else:
            gen_result = None

        if frame_count == 0 and isinstance(gen_result, tuple) and gen_result[-1] == NO_DECODER_SUMMARY:
            # Already logged, once, by the FFmpeg run that found it.
            record_failure((Feature.PREVIEWS,), canonical_path, NO_DECODER_SUMMARY)
            return MultiServerResult(
                canonical_path=canonical_path, status=MultiServerStatus.NO_FRAMES, message=NO_DECODER_SUMMARY
            )

        if frame_count == 0 and not cache_hit and not os.path.isfile(canonical_path):
            # FFmpeg found the file gone (an upgrade replacing it mid-run): the same outcome as the checks around it.
            moved_to, sibling_candidates = _probe_sibling_mounts(canonical_path, registry)
            return _source_missing_result(canonical_path, registry, [] if moved_to else sibling_candidates)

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
        if not cache_hit and use_frame_cache:
            cache.put(
                canonical_path,
                frame_dir=Path(tmp_path),
                frame_count=frame_count,
                extraction_key=extraction_key,
                source_fingerprint=source_fingerprint,
            )
            slot_emptied = False

        # ``width``/``height`` are documentation-only on BifBundle —
        # adapters that need real frame dimensions (Jellyfin tile-grid)
        # measure them off the first JPG on disk. We surface what we
        # know from generate_images: it returns a tuple whose 4th
        # element is the requested width when the cache miss path ran;
        # cache-hit and non-tuple branches fall back to the default
        # 320x180 the FFmpeg pass uses.
        gen_width = int(gen_result[3]) if isinstance(gen_result, tuple) and len(gen_result) > 3 else 320

        # Keep server attribution on each bundle while sharing frames and
        # the source snapshot across all destinations.
        def _bundle_for_server(server: MediaServer) -> BifBundle:
            return BifBundle(
                canonical_path=canonical_path,
                frame_dir=Path(tmp_path),
                bif_path=None,
                frame_interval=int(getattr(config, "thumbnail_interval", 10) or 10),
                width=gen_width,
                height=180,
                frame_count=frame_count,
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
        for server, adapter, item_id_hint in publishers:
            if _source_changed():
                return _source_changed_result()
            _phase(f"Publishing to {server.name}…")
            item_id = resolve_item_id(server, item_id_hint)
            outcome = _publish_one(
                server,
                adapter,
                _bundle_for_server(server),
                item_id,
                skip_if_exists=not forced_regenerate and server.id not in older_server_ids,
                frame_source=upstream_frame_source,
                deleted_paths=deleted_paths,
            )
            # One INFO line per publisher so an op debugging "which
            # server got the BIF and which didn't?" can scan the log
            # by canonical_path. ``output`` makes the destination
            # explicit on the same line — no need to cross-reference
            # the preceding "Wrote preview file" line.
            log_fn = logger.info if outcome.status in _PUBLISHED_LIKE_STATUSES else logger.warning
            if outcome.status in (
                PublisherStatus.SKIPPED_OUTPUT_EXISTS,
                PublisherStatus.SKIPPED_NOT_INDEXED,
                PublisherStatus.SKIPPED_NOT_IN_LIBRARY,
            ):
                log_fn = logger.info  # skipped is normal, not an error
            log_fn(
                "Publisher result: server={} adapter={} status={} item_id={} output={} message={!r}",
                server.name,
                adapter.name,
                outcome.status.value,
                item_id or "-",
                str(outcome.output_paths[0]) if outcome.output_paths else "-",
                outcome.message,
            )
            results.append(outcome)

        any_published = any(r.status in _PUBLISHED_LIKE_STATUSES for r in results)
        all_failed = all(r.status is PublisherStatus.FAILED for r in results)

        if any_published:
            status = MultiServerStatus.PUBLISHED
        elif all_failed:
            status = MultiServerStatus.FAILED
        elif results and all(
            r.status in (PublisherStatus.SKIPPED_NOT_INDEXED, PublisherStatus.SKIPPED_NOT_IN_LIBRARY) for r in results
        ):
            # Distinct from SKIPPED so the file outcome and the
            # per-server chip render the same thing. Otherwise the row
            # shows "Already Existed" while the chip says "Not indexed",
            # confusing users into thinking the BIF is on disk when in
            # fact the server just hasn't scanned the file yet.
            # SKIPPED_NOT_IN_LIBRARY collapses into the same aggregate —
            # both mean "waiting on a server-side scan to finish" and
            # both go through the same retry path.
            status = MultiServerStatus.SKIPPED_NOT_INDEXED
        else:
            # No publisher actually wrote, but at least one wasn't a
            # hard failure — every publisher was skipped (output exists /
            # mixed not-indexed + output-exists). Reserve PUBLISHED for
            # "≥1 wrote" so callers don't conflate the two.
            status = MultiServerStatus.SKIPPED

        published_count = sum(1 for r in results if r.status in _PUBLISHED_LIKE_STATUSES)
        pending_registration_count = sum(
            1 for r in results if r.status is PublisherStatus.PUBLISHED_PENDING_REGISTRATION
        )
        skipped_count = sum(
            1
            for r in results
            if r.status
            in (
                PublisherStatus.SKIPPED_OUTPUT_EXISTS,
                PublisherStatus.SKIPPED_NOT_INDEXED,
                PublisherStatus.SKIPPED_NOT_IN_LIBRARY,
            )
        )
        failed_count = sum(1 for r in results if r.status is PublisherStatus.FAILED)
        # ``published`` here counts both fully-PUBLISHED and
        # PUBLISHED_PENDING_REGISTRATION (output is on disk for both).
        # The ``pending_registration`` field surfaces the subset still
        # waiting for the server to index the file so a retry can fire
        # the plugin-bridge / metadata-refresh endpoints. Omitted when
        # zero so the common case stays terse.
        if pending_registration_count:
            logger.info(
                "Dispatch complete: {}: {} (published {}, waiting for server to index {}, skipped {}, failed {}, {} frames)",
                canonical_path,
                status.value,
                published_count,
                pending_registration_count,
                skipped_count,
                failed_count,
                frame_count,
            )
        else:
            logger.info(
                "Dispatch complete: {}: {} (published {}, skipped {}, failed {}, {} frames)",
                canonical_path,
                status.value,
                published_count,
                skipped_count,
                failed_count,
                frame_count,
            )

        # Retry scheduling moved to the job orchestrator
        # (web/routes/job_runner.py) — pending outcomes here are surfaced
        # via the per-file JSONL and the orchestrator spawns ONE retry
        # Job for the whole batch instead of N per-file Timers.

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
                config=config,
            )
        except Exception as exc:
            logger.warning(
                "Orphan cleanup raised an unexpected error for {}: {}. "
                "Sidecars from a previous release group may remain on disk; "
                "the next successful dispatch on the same folder will retry.",
                canonical_path,
                exc,
            )

        return MultiServerResult(
            canonical_path=canonical_path,
            status=status,
            publishers=results,
            frame_count=frame_count,
            message=with_cut_short_note(_summarise_results(results, status), status, cut_short_s),
            slow_path_interval=int(config.plex_bif_frame_interval) if took_slow_path else None,
            cut_short_s=cut_short_s,
        )
    finally:
        # Only clean up tmp dirs that are *not* in the cache. Cache
        # entries persist for TTL so subsequent webhooks hit them.
        if cleanup_path is not None:
            _cleanup_temp_directory(cleanup_path)
        if slot_emptied:
            cache.invalidate(canonical_path)
        # Release the generation lock so waiting concurrent dispatchers
        # for the same canonical path can wake up and hit the now-
        # populated cache.
        if generation_lock is not None:
            generation_lock.release()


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
    regenerate: bool = False,
    use_frame_cache: bool = True,
    schedule_retry_on_not_indexed: bool = True,
    retry_attempt: int = 0,
    server_id_filter: str | Collection[str] | None = None,
    phase_callback=None,
    chapter_progress_callback=None,
    deleted_paths: list[str] | None = None,
    display_name: str | None = None,
    source: str | None = None,
    originating_job_id: str | None = None,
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
        use_frame_cache=use_frame_cache,
        schedule_retry_on_not_indexed=schedule_retry_on_not_indexed,
        retry_attempt=retry_attempt,
        server_id_filter=server_id_filter,
        phase_callback=phase_callback,
        deleted_paths=deleted_paths,
        display_name=display_name,
        source=source,
        originating_job_id=originating_job_id,
        check_only=check_only,
    )
    enabled = {
        cfg.id: cfg
        for cfg in registry.configs()
        if cfg.enabled
        and cfg.type is ServerType.PLEX
        and cfg.output.get("chapter_thumbnails") is True
        and _pin_includes(server_id_filter, cfg.id)
        and not only_in_photo_libraries([(cfg, None, find_library_matches(canonical_path, [cfg]))])
    }
    if not enabled:
        return _process_canonical_path_previews(canonical_path, registry, config, **options)

    from ..servers.plex_chapters import ChapterError
    from .chapters import (
        ChapterOutcome,
        ChapterPlan,
        _failure,
        chapter_work_needed,
        chapters_older,
        prepare_chapters,
        publish_chapters,
    )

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
            if exc.code != "several_items" or item_id is not None:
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
                trust_server_hash=_is_bulk_scan(source, config),
                regenerate=regenerate,
                source_fingerprint=fingerprint,
                reuse_recent_checks=True,
            )

        preparing_chapters()
        for server, _adapter, hint in _resolve_publishers(path, registry, item_id_by_server=item_id_by_server):
            if server.id not in enabled:
                continue
            try:
                bare_hint = int(str(hint).rsplit("/", 1)[-1]) if hint else None
                plans[server.id] = each_item(server, path, bare_hint, partial(plan_item, server))
            except CancellationError:
                raise
            except (ChapterError, OSError, ValueError, RuntimeError, requests.RequestException) as exc:
                planning_failures[server.id] = _failure(exc)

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
    result = _process_canonical_path_previews(
        canonical_path, registry, config, source_fingerprint=preview_fingerprint, **options
    )
    if result.status not in {
        MultiServerStatus.PUBLISHED,
        MultiServerStatus.SKIPPED,
        MultiServerStatus.NEEDS_GENERATION,
    }:
        return result
    if result.canonical_path != canonical_path:
        plans.clear()
        planning_failures.clear()
        prepare(result.canonical_path)
    if plans:
        preparing_chapters()
    redo_chapters_older = "chapter_thumbnails" in getattr(config, "redo_older", ())
    needs_chapters = any(
        chapter_work_needed(plan, regenerate=regenerate, redo_older=redo_chapters_older)
        for item_plans in plans.values()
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
                trust_server_hash=_is_bulk_scan(source, config),
                regenerate=regenerate,
            )

        published = []
        regenerated = False
        for item_id, plan in item_plans:
            try:
                if not same_source(get_source_fingerprint(result.canonical_path), plan.source_fingerprint):
                    raise SourceFileChangedError("Source changed while waiting for Plex Analyze")
                # A file that became several items after planning (a new double episode Plex had not indexed yet).
                server = cast("MediaServer", plan.server)
                fresh = each_item(server, result.canonical_path, item_id, partial(reread, server))
            except CancellationError:
                raise
            except (ChapterError, OSError, ValueError, RuntimeError, requests.RequestException) as exc:
                published.append((_failure(exc), False))
                continue
            for _each, fresh_plan in fresh:
                forced = regenerate and not regenerated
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
                    published.append((_failure(exc), False))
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
        if publisher.status not in _PUBLISHED_LIKE_STATUSES | {PublisherStatus.SKIPPED_OUTPUT_EXISTS}:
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
                outcome = _failure(exc)
            else:
                if not refreshed:
                    outcome = ChapterOutcome(
                        "waiting", message="Waiting for Plex Analyze before chapter registration", retryable=True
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
    if changed:
        result.status = MultiServerStatus.PUBLISHED
    rewritten = None
    if incomplete:
        rewritten = "Previews ready; chapter work incomplete"
    elif changed and scrubbers_existed:
        # Counted as generated, so say the scrubber previews were reused rather than regenerated (#436).
        rewritten = "Chapter thumbnails updated; previews already existed"
    elif changed:
        rewritten = "Enabled preview outputs ready"
    if rewritten is not None:
        result.message = with_cut_short_note(rewritten, result.status, result.cut_short_s)
    return result
