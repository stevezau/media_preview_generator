"""Removes the previews left beside videos that are no longer there."""

from __future__ import annotations

import os
import shutil
import unicodedata
from pathlib import Path
from typing import TYPE_CHECKING

from loguru import logger

from ..config.paths import expand_path_mapping_candidates
from ..output import EmbyBifAdapter, JellyfinTrickplayAdapter, adapter_name
from ..output.base import OutputAdapter
from ..servers.base import ServerConfig
from ..servers.ownership import find_library_matches
from ..utils import sanitize_path
from .generator import (
    first_in_job,
)
from .preview_sources import name_key

if TYPE_CHECKING:
    from ..servers.registry import ServerRegistry


# Extensions that are never a source video. The orphan sweep treats every other file in a folder as live
# media, so a format missing from a video allow-list can never get its sidecars deleted.
_NON_MEDIA_EXTS: frozenset[str] = frozenset(
    {
        ".bif", ".meta", ".tmp", ".part", ".nfo", ".jpg", ".jpeg", ".png", ".webp", ".gif", ".srt", ".ass",
        ".ssa", ".sub", ".idx", ".vtt", ".sup", ".smi", ".lrc", ".xml", ".txt", ".json", ".db", ".edl", ".mka",
    }
)  # fmt: skip


# The preview formats written beside the video, by ``output.adapter`` name.
_SIDECAR_ADAPTERS: dict[str, type[OutputAdapter]] = {
    "emby_sidecar": EmbyBifAdapter,
    "jellyfin_trickplay": JellyfinTrickplayAdapter,
}


def _adapters_for_cleanup(registry: ServerRegistry) -> list[OutputAdapter]:
    """Return one adapter per preview format the configured servers write beside the video, for the orphan sweep.

    The names to look for don't depend on a server's own settings, so its adapter isn't built from them: a server that
    can't publish (no Plex config folder, an unknown format) is reported where a file was meant for it, not once per
    file cleaned up after. Plex's previews live in the Plex config folder, so a Plex-only setup never lists the media
    folder (a network round trip per file).
    """
    formats = {adapter_name(cfg) for cfg in registry.configs()}
    return [adapter_class() for name, adapter_class in _SIDECAR_ADAPTERS.items() if name in formats]


def cleanup_orphaned_outputs(
    canonical_path: str,
    *,
    deleted_paths: list[str] | None,
    registry: ServerRegistry,
) -> list[Path]:
    """Remove orphaned per-media sidecars next to ``canonical_path``.

    Two passes, both idempotent:

    1. **Targeted (webhook-driven).** For each path in ``deleted_paths``
       (typically Radarr/Sonarr's ``deletedFiles[]`` from an upgrade
       event), remove the previews of that name from its own folder
       (:func:`_remove_previews_of_deleted`). Precise: never touches
       anything except the named upgrade victim, or any folder outside
       the servers' libraries.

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
    removed: list[Path] = []
    adapters = _adapters_for_cleanup(registry)
    if not adapters:
        return removed

    media_dir = Path(canonical_path).parent

    # --- Pass 1: targeted webhook-driven removal --------------------
    for deleted_path in deleted_paths or []:
        removed.extend(_remove_previews_of_deleted(deleted_path, canonical_path, registry.configs(), adapters))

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
            logger.warning("Cleanup: couldn't remove unfinished preview files in {}: {}", media_dir, exc)
        try:
            for orphan in adapter.list_orphans_in_folder(media_dir, live_basenames):
                if orphan in removed:
                    # Already taken out by the targeted pass.
                    continue
                # A Mac or ZFS disk can list the video's name decomposed and its preview's composed.
                if unicodedata.normalize("NFC", adapter.source_stem(orphan)) in live_composed:
                    continue
                for gone in _remove_own(adapter, orphan):
                    removed.append(gone)
                    logger.info("Cleanup: removed the preview {} (its video is gone)", gone)
        except OSError as exc:
            logger.warning("Cleanup: couldn't look for leftover previews in {}: {}", media_dir, exc)

    return removed


def _remove_previews_of_deleted(
    deleted_path: str, canonical_path: str, configs: list[ServerConfig], adapters: list[OutputAdapter]
) -> list[Path]:
    """Remove the previews beside a file Radarr or Sonarr says it deleted.

    They lie in the deleted file's own folder, which an upgrade across seasons leaves behind. The path is as the sender
    sees it, so every local form of it is tried, inside a library folder only. The forms are judged together: on a
    pooled mount the video can be on one disk and its preview on another, so nothing is removed while any of them, or
    a video of that name in any of their folders, is still there, or while one of those folders can't be read. A video
    is still there when it was replaced in place, or when the path is another file's of a season pack (each file's
    cleanup gets every deleted path) that came back in another container.

    Args:
        deleted_path: The deleted file as the sender reports it.
        canonical_path: The file this cleanup runs for.
        configs: Every server's settings, for the path mappings and libraries.
        adapters: The formats to look for.

    Returns:
        The paths removed.
    """
    mappings = [m for cfg in configs for m in (cfg.path_mappings or []) if isinstance(m, dict)]
    local_forms = list(dict.fromkeys(map(sanitize_path, expand_path_mapping_candidates(deleted_path, mappings))))
    if not local_forms:
        return []
    if any(os.path.lexists(path) for path in local_forms):
        logger.debug("Cleanup: {!r} is still on disk, so it was replaced in place; keeping its previews.", deleted_path)
        return []

    canonical = Path(canonical_path)
    name = name_key(Path(local_forms[0]).stem)
    live_stems: dict[Path, set[str]] = {}
    for path in local_forms:
        folder = Path(path).parent
        if not find_library_matches(path, configs):
            logger.debug("Cleanup: {!r} is in no library folder; leaving its folder alone.", path)
            continue
        if name == name_key(canonical.stem) and name_key(folder.name) == name_key(canonical.parent.name):
            logger.debug("Cleanup: {!r} is the new file's folder seen through another mount; skipping it.", path)
            continue
        try:
            live_stems[folder] = {video.stem for video in _list_media_files(folder)}
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as exc:  # ValueError: a null byte in the sender's path
            logger.debug("Cleanup: can't list {}, so keeping the previews of {!r}: {}", folder, deleted_path, exc)
            return []
    if any(name == name_key(stem) for stems in live_stems.values() for stem in stems):
        logger.debug("Cleanup: a video with the name of {!r} is there; keeping its previews.", deleted_path)
        return []

    removed: list[Path] = []
    for folder, stems in live_stems.items():
        for adapter in adapters:
            try:
                for orphan in adapter.list_orphans_in_folder(folder, stems):
                    # Other orphans of the folder are the sweep's business, where the sweep runs.
                    if name_key(adapter.source_stem(orphan)) != name:
                        continue
                    for gone in _remove_own(adapter, orphan):
                        removed.append(gone)
                        logger.info(
                            "Cleanup: removed the old preview {} (Radarr or Sonarr replaced {!r})", gone, deleted_path
                        )
            except OSError as exc:
                logger.warning("Cleanup: couldn't remove the old previews of {!r}: {}", deleted_path, exc)
    return removed


def _remove_own(adapter: OutputAdapter, orphan: Path) -> list[Path]:
    """Delete what of ``orphan`` carries this app's note; return what went (``orphan`` itself when all of it did).

    What stays is said in the job log once per job: a preview without a note may be Emby's or Jellyfin's own, or one
    this app made before it wrote notes.
    """
    parts = adapter.made_here(orphan)
    removed = [part for part in parts if _safe_remove(part)]
    if removed and orphan not in parts:
        try:
            orphan.rmdir()  # only when nothing else was in it
            return [orphan]
        except OSError:
            pass
    if orphan not in parts and first_in_job("kept previews without a note"):
        logger.info(
            "Cleanup: previews of videos that are gone are kept when they carry no note from this app, for example "
            "{}. They may be Emby's or Jellyfin's own, or from an earlier version of this app. Delete them by hand "
            "if you don't want them.",
            orphan,
        )
    return removed


def _list_media_files(folder: Path) -> list[Path]:
    """Return everything directly under ``folder`` that could be a source video (no recursion).

    Only the folder's own listing decides. Asking for each file would call a video gone when it can't be reached right
    now (a link whose target is offline, a stale network handle, an I/O error), and its previews would be deleted.
    Deny-list on purpose too: a file with an unrecognised extension counts as media, so the orphan sweep never deletes
    the sidecars of a video format it has not heard of.

    Raises:
        OSError: The folder can't be listed.
    """
    with os.scandir(folder) as entries:
        return [
            Path(entry.path)
            for entry in entries
            if os.path.splitext(entry.name)[1].lower() not in _NON_MEDIA_EXTS and not _is_folder(entry)
        ]


def _is_folder(entry: os.DirEntry[str]) -> bool:
    """Whether a listed entry is itself a folder; a link to one, or an entry whose kind can't be read, isn't."""
    try:
        return entry.is_dir(follow_symlinks=False)
    except OSError:
        return False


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
    except OSError as exc:
        logger.warning(
            "Cleanup: could not remove {} ({}: {}). Leaving it in place.",
            path,
            type(exc).__name__,
            exc,
        )
        return False
