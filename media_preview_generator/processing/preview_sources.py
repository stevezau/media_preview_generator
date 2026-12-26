"""What a preview is made from: an existing BIF worth reusing, or why the source file cannot be read."""

from __future__ import annotations

import os
import re
import unicodedata
from collections.abc import Collection
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

from loguru import logger

from ..filesystem import gone_from_disk
from ..markers.external_ids import AIR_DATE_RE, EPISODE_CODE_RE, ids_from_path, is_extra, is_season_folder
from ..markers.missing import disk_roots, library_folders
from ..output import BifBundle, JellyfinTrickplayAdapter
from ..output.base import OutputAdapter
from ..output.bif_reader import read_bif_metadata, unpack_bif_to_jpegs
from ..output.journal import (
    outputs_fresh_for_source,
    outputs_have_content,
)
from ..output.plex_hash import SourceFingerprint, get_source_fingerprint, same_source
from ..servers.base import MediaServer, ServerConfig
from ..servers.ownership import find_library_matches
from ..utils import VIDEO_EXTENSIONS
from .ffmpeg_output import clean_output_images
from .publish_results import MultiServerResult, MultiServerStatus

if TYPE_CHECKING:
    from ..config import Config
    from ..servers.registry import ServerRegistry


# Library kinds that hold movies: Plex's section METADATA_TYPE and Emby/Jellyfin's CollectionType.
MOVIE_LIBRARY_KINDS: frozenset[str] = frozenset({"movie", "movies"})


def frame_extraction_key(config: Config) -> tuple[int, int, str]:
    """Return the settings that shape extracted frames, for the frame cache to match on.

    Interval, JPEG quality and tone-map algorithm are the only config values
    ``generate_images`` feeds into FFmpeg that change the JPGs; the scale is
    fixed at 320x240.
    """
    return (config.thumbnail_interval, config.thumbnail_quality, config.tonemap_algorithm)


@dataclass(frozen=True)
class SourceFile:
    """The video a dispatch works on, as it was stat'ed before anything was read from it."""

    path: str
    fingerprint: SourceFingerprint
    # Plex's per-part hash may stand in for reading the file (after a name + size match).
    trust_server_hash: bool

    def changed(self) -> bool:
        try:
            return not same_source(get_source_fingerprint(self.path), self.fingerprint)
        except OSError:
            return True

    def gone_result(self, registry: ServerRegistry) -> MultiServerResult | None:
        """The missing-source result when the file went away after the up-front check, else None."""
        if os.path.isfile(self.path):
            return None
        moved_to, sibling_candidates = probe_sibling_mounts(self.path, registry)
        return source_missing_result(self.path, registry, [] if moved_to else sibling_candidates)

    def lookup_bundle(self) -> BifBundle:
        """A bundle with no frames, for asking an adapter where its output goes."""
        return BifBundle.for_lookup(
            self.path, source_fingerprint=self.fingerprint, trust_server_hash=self.trust_server_hash
        )

    def bundle_for(self, server: MediaServer, frame_dir: str) -> BifBundle:
        """The frames to publish on ``server``."""
        return BifBundle(
            canonical_path=self.path,
            frame_dir=Path(frame_dir),
            server_display_name=server.name,
            source_fingerprint=self.fingerprint,
            trust_server_hash=self.trust_server_hash,
        )


def try_reuse_existing_bif(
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
            if not outputs_fresh(adapter, [candidate], canonical_path, require_source_fingerprint=True):
                # The BIF exists but the source has changed since it was
                # written — using these stale frames would give the user
                # previews from the *previous* version of the file. Pass.
                continue
            try:
                bif_metadata = read_bif_metadata(candidate_str)
            except Exception as exc:
                logger.warning(
                    "Couldn't read the preview file {} ({}: {}), so its thumbnails aren't reused.",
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
                logger.info("Not reusing {}'s preview file {}: {}.", server.name, candidate_str, why)
                continue
            try:
                os.makedirs(out_dir, exist_ok=True)
                # BIF writers pack every .jpg in the folder: frames a stopped run or a failed unpack left would follow.
                clean_output_images(out_dir)
                count = unpack_bif_to_jpegs(candidate_str, out_dir)
            except Exception as exc:
                logger.warning(
                    "Couldn't unpack the preview file {} ({}: {}), so its thumbnails aren't reused.",
                    candidate_str,
                    type(exc).__name__,
                    exc,
                )
                continue
            if count > 0:
                logger.info(
                    "Unpacked {} thumbnail(s) from {} ({}) for {}",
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


def probe_sibling_mounts(canonical_path: str, registry) -> tuple[str | None, list[str]]:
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
    # Collect every distinct local_prefix across all enabled servers
    # that has a non-empty value. Sort longest-first so a mount inside
    # another (/mnt/disk1 in /mnt) is the one that matches.
    prefixes: set[str] = set()
    for cfg in registry.configs():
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
        if os.path.isfile(candidate):
            logger.debug("Sibling-mount probe: {} found at sibling mount {}", canonical_path, candidate)
            return candidate, tried
    logger.debug(
        "Sibling-mount probe for {}: none of the {} sibling mount(s) held the file ({})",
        canonical_path,
        len(tried),
        ", ".join(tried),
    )
    return None, tried


def _entry_mtime(entry: os.DirEntry) -> float:
    try:
        return entry.stat().st_mtime
    except OSError:
        return 0.0


def name_key(name: str) -> str:
    return unicodedata.normalize("NFC", name).casefold()


def _in_movie_library(canonical_path: str, configs: list[ServerConfig]) -> bool:
    """Whether every library holding ``canonical_path`` is a movie library (unknown kinds count as not)."""
    kind_by_library = {(cfg.id, lib.id): (lib.kind or "").lower() for cfg in configs for lib in cfg.libraries}
    kinds = {
        kind_by_library.get((m.server_id, m.library_id), "") for m in find_library_matches(canonical_path, configs)
    }
    return bool(kinds) and kinds <= MOVIE_LIBRARY_KINDS


def _air_date(file_name: str) -> tuple[str, str, str] | None:
    """The (year, month, day) of the first full YYYY-MM-DD date in a file name (``.`` and ``_`` also split it)."""
    match = AIR_DATE_RE.search(file_name)
    return match.groups() if match else None  # type: ignore[return-value]


def _date_title(file_name: str) -> str:
    """The episode title after the air date, lowercase alphanumerics only (``""`` when the name has none).

    Quality tags start at the first ``[``; without any, a trailing ``-GROUP`` is dropped.
    """
    stem = os.path.splitext(file_name)[0]
    match = AIR_DATE_RE.search(stem)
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
    if is_season_folder(os.path.basename(folder)):
        parent = os.path.dirname(folder)
        if parent.rstrip("/") not in roots and any(parent.startswith(root + "/") for root in roots):
            folders.append(parent)
        return folders
    try:
        with os.scandir(folder) as entries:
            seasons = [
                entry.path for entry in entries if is_season_folder(entry.name) and entry.is_dir(follow_symlinks=False)
            ]
    except OSError:
        return folders
    folders.extend(sorted(seasons)[:_MAX_SEASON_SUBFOLDERS])
    return folders


def _show_title_key(file_name: str) -> str:
    """The letters and digits of the title before the SxxEyy token or, in a dated name, the air date, case folded.

    ``""`` when the name has neither.
    """
    stem = os.path.splitext(file_name)[0]
    marker = EPISODE_CODE_RE.search(stem) or AIR_DATE_RE.search(stem)
    head = stem[: marker.start()] if marker else ""
    return re.sub(r"[\W_]+", "", name_key(head))


def _scan_videos(folder: str, missing_key: str) -> list[os.DirEntry] | None:
    """The video files of a folder, or ``None`` when one is the missing file under another spelling or it can't be
    read."""
    videos: list[os.DirEntry] = []
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                if name_key(entry.name) == missing_key:
                    return None
                if os.path.splitext(entry.name)[1].lower() in VIDEO_EXTENSIONS and entry.is_file():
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
    missing_key = name_key(name)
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


def source_missing_result(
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
    # SKIPPED_FILE_NOT_FOUND (not FAILED) so the preview job's retry
    # (``jobs/preview_retry.py``) picks it up and reschedules — webhooks fire at
    # download-START in many *arrs, so a "file missing" right now
    # is usually "still copying", which the retry backoff (1m, 2m,
    # 5m, …) is exactly designed to wait through.
    return MultiServerResult(
        canonical_path=canonical_path,
        status=MultiServerStatus.SKIPPED_FILE_NOT_FOUND,
        message=f"Source file not found: {canonical_path}",
    )


def outputs_fresh(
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
