"""Jellyfin native trickplay output adapter.

Produces Jellyfin 10.10+'s **native** "saved with media" trickplay layout —
the format Jellyfin's own ``Library/PathManager.GetTrickplayDirectory(item, saveWithMedia=true)``
returns, so Jellyfin's import-existing-tiles path
(``TrickplayManager.RefreshTrickplayDataAsync``) finds our output, registers
the resolution in its DB, and skips spawning ffmpeg.

Output layout under the media file's directory::

    <basename>.trickplay/
        <width> - <tileW>x<tileH>/
            0.jpg                   # sheet 0: tiles 0..(tileW*tileH - 1)
            1.jpg                   # sheet 1: next tileW*tileH tiles
            ...

That is the EXACT layout Jellyfin's ``PathManager.GetTrickplayDirectory``
emits for ``saveWithMedia=true`` plus the ``"<width> - <tileW>x<tileH>"``
sub-directory ``TrickplayManager.GetTrickplayDirectory`` constructs. No
manifest JSON is written — Jellyfin synthesises its own ``TrickplayInfo``
DB row from the on-disk file count + the tile geometry encoded in the
sub-dir name.

Publish is **atomic** — tiles are packed into a sibling staging directory
and only rename'd into place when every sheet is written. This closes the
race where Jellyfin's 3 AM ``TrickplayImagesTask`` (or a scan-triggered
refresh) could land mid-write, synthesise ``TrickplayInfo`` from a partial
set, and permanently poison its DB with the wrong ``ThumbnailCount``
(``TrickplayManager.cs`` L243–291 short-circuits on any existing tile count).

The required Jellyfin library options for this layout to be picked up::

    EnableTrickplayImageExtraction = true   # detection / serving gate
    SaveTrickplayWithMedia        = true    # look in <basename>.trickplay/...
    ExtractTrickplayImagesDuringLibraryScan = false  # with plugin (Mode A)
                                             # or true without (Mode B)

Note that ``EnableTrickplayImageExtraction = false`` is destructive in
Jellyfin — it deletes the trickplay directory on the next refresh
(``TrickplayManager.cs`` L118–133).

References:
    * Jellyfin ``PathManager.GetTrickplayDirectory`` (release-10.11.z) —
      https://github.com/jellyfin/jellyfin/blob/release-10.11.z/Emby.Server.Implementations/Library/PathManager.cs
    * Jellyfin ``TrickplayManager.RefreshTrickplayDataAsync`` (release-10.11.z) —
      https://github.com/jellyfin/jellyfin/blob/release-10.11.z/Jellyfin.Server.Implementations/Trickplay/TrickplayManager.cs
    * The earlier layout was ``<dir>/trickplay/<basename>-<width>/<i>.jpg`` plus
      a ``<basename>-<width>.json`` manifest. Jellyfin 10.10+ never looked
      there — the output existed but rendered nowhere.
"""

from __future__ import annotations

import contextlib
import math
import os
import re
import shutil
import stat
import uuid
from pathlib import Path, PureWindowsPath

from loguru import logger
from PIL import Image

from ..config import DEFAULT_PREVIEW_WIDTH
from ..servers.base import MediaServer
from .base import BifBundle, OutputAdapter, is_stale_write, log_write_denied

# Jellyfin's native format groups thumbnails into 10x10 sheets. The
# server reads this geometry from the sheet sub-directory name; changing
# either dimension WITHOUT also changing the sub-directory name would
# silently desync Jellyfin's tile-picker math from our layout.
_TILE_W = 10
_TILE_H = 10
_TILES_PER_SHEET = _TILE_W * _TILE_H

# Ends the name of a sheet being copied into the live folder. Not ``.jpg``: Jellyfin counts every ``.jpg`` there.
_SHEET_COPY_SUFFIX = ".new"

# The hidden folders a publish works through, ``.<trickplay folder>.staging`` and ``.old``: beside the video, where the
# trickplay folder is ``<basename>.trickplay``, and in Jellyfin's data folder, where it is the item's GUID.
_MEDIA_WRITE_FOLDER = re.compile(r"\..+\.trickplay\.(?:staging|old)", re.DOTALL)
_OFFMEDIA_WRITE_FOLDER = re.compile(r"\.[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\.(?:staging|old)")

# Jellyfin's off-media (``SaveTrickplayWithMedia=false``) trickplay folder,
# relative to the config/program-data root. ``ApplicationPaths.TrickplayPath``
# = ``<ProgramDataPath>/data/trickplay`` and is stable across all supported
# versions (plugin floor is 10.11+). The plugin's ``Ping`` reports the live
# value, which the server caches and the adapter prefers over this default
# — so a future Jellyfin path move is picked up automatically.
_DEFAULT_TRICKPLAY_ROOT = "data/trickplay"

# Markers that identify a directory as Jellyfin's config dir (vs a media folder
# or unrelated path). The off-media write target's first segment (``data`` by
# default) is the primary one; the rest cover both the official and linuxserver
# images, before or after first boot. Any ONE present is enough.
_JELLYFIN_CONFIG_MARKERS = ("plugins", "config", ".jellyfin-data", "system.xml")


def normalize_trickplay_root(reported: str | None) -> str:
    """Turn the trickplay root a Jellyfin server reports into a path relative to its config folder.

    The server is another machine and this path is written to, so it is checked before it is used. A Jellyfin on
    Windows reports ``data\\trickplay``; Windows path rules split on both separators.

    Args:
        reported: The root as the plugin sent it; empty or ``None`` when it sent none.

    Returns:
        The root with forward slashes, or ``data/trickplay`` when nothing was reported.

    Raises:
        ValueError: The root is absolute, has a drive letter, contains ``..`` or names no folder at all, so it
            isn't a folder inside the config folder.
    """
    root = (reported or "").strip()
    if not root:
        return _DEFAULT_TRICKPLAY_ROOT
    path = PureWindowsPath(root)
    if path.anchor or not path.parts or ".." in path.parts:
        raise ValueError(
            f"Jellyfin reports {reported!r} as its trickplay folder, which isn't a folder inside its config folder"
        )
    return path.as_posix()


def jellyfin_config_data_marker(trickplay_root: str = _DEFAULT_TRICKPLAY_ROOT) -> str:
    """First path segment of the off-media trickplay root — the ``data`` dir
    off-media trickplay is written into (``<config>/<data_marker>/trickplay``).

    For a root the publisher refuses, the default's: the marker only names the folder to look for in a message.
    """
    try:
        root = normalize_trickplay_root(trickplay_root)
    except ValueError:
        root = _DEFAULT_TRICKPLAY_ROOT
    return root.split("/", 1)[0]


def looks_like_jellyfin_config_dir(folder: str, trickplay_root: str = _DEFAULT_TRICKPLAY_ROOT) -> bool:
    """Best-effort check that ``folder`` is Jellyfin's config directory.

    Off-media trickplay writes into ``<folder>/<trickplay_root>``; a real
    Jellyfin config dir (official or linuxserver image) holds that root's first
    segment (``data`` by default) plus ``plugins``/``config``. Any one marker is
    enough — the goal is to reject a media folder or unrelated path, not to be
    exhaustive. Shared by the Setup Health probe and the inline field validator
    so they can never disagree. Mirrors Plex's Media/localhost structural check.
    False as well for a root the publisher refuses to write to.
    """
    if not folder or not os.path.isdir(folder):
        return False
    try:
        normalize_trickplay_root(trickplay_root)
    except ValueError:
        return False
    markers = (jellyfin_config_data_marker(trickplay_root), *_JELLYFIN_CONFIG_MARKERS)
    return any(os.path.exists(os.path.join(folder, marker)) for marker in markers)


def normalize_item_guid(item_id: str) -> str:
    """Normalise a Jellyfin item id to its dashed-lowercase ``"D"`` form.

    Jellyfin's REST API returns dashless 32-hex ids while the on-disk
    off-media shard uses ``item.Id.ToString("D")`` (dashed, lowercase).
    :class:`uuid.UUID` accepts either form and renders the canonical
    dashed-lowercase string, guaranteeing our path matches what Jellyfin
    reads at playback. Raises :class:`ValueError` on a non-GUID input.
    """
    return str(uuid.UUID(str(item_id)))


class JellyfinTrickplayAdapter(OutputAdapter):
    """Publish Jellyfin's native saved-with-media tile layout next to the media file.

    Args:
        width: Pixel width of each thumbnail. Encoded in the sheet
            sub-directory name (Jellyfin's tile-picker reads it from
            there), so every tile is made exactly this wide.
        frame_interval: Seconds between successive frames. Not encoded
            into the layout at all (Jellyfin tracks interval per-item
            in its DB and recomputes from the file count + duration if
            unset). Kept on the adapter for symmetry with EmbyBifAdapter.
        jpeg_quality: Output JPEG quality for the assembled sheets
            (Jellyfin's own default is 90; we mirror it).
        save_with_media: ``True`` (default) writes the media-adjacent
            layout (``<media>/<basename>.trickplay/…``, requires the
            library option ``SaveTrickplayWithMedia=true``). ``False``
            writes Jellyfin's off-media data-folder layout
            (``<jellyfin_config_folder>/data/trickplay/<id[:2]>/<id>/…``),
            keying the path by the item GUID — so off-media mode reports
            ``needs_server_metadata() == True``.
        jellyfin_config_folder: This container's read-write mount of the
            Jellyfin server's config dir. Required for off-media mode;
            ignored for media-adjacent.
        trickplay_root: Off-media trickplay folder relative to the config
            root. Defaults to ``data/trickplay``; a server that reports a
            live value via the plugin's ``Ping`` overrides this per call.
    """

    def __init__(
        self,
        *,
        width: int = DEFAULT_PREVIEW_WIDTH,
        frame_interval: int = 10,
        jpeg_quality: int = 90,
        save_with_media: bool = True,
        jellyfin_config_folder: str | None = None,
        trickplay_root: str = _DEFAULT_TRICKPLAY_ROOT,
    ) -> None:
        self._width = int(width)
        self._frame_interval = int(frame_interval)
        self._jpeg_quality = int(jpeg_quality)
        self._save_with_media = bool(save_with_media)
        self._jellyfin_config_folder = jellyfin_config_folder or None
        self._trickplay_root = trickplay_root or _DEFAULT_TRICKPLAY_ROOT

    @property
    def name(self) -> str:
        return "jellyfin_trickplay"

    def needs_server_metadata(self) -> bool:
        # Media-adjacent: tile layout + geometry derive from
        # ``canonical_path`` alone, so ``item_id`` is an optional fast-path
        # and ``publish()`` writes fine with ``item_id=None``.
        # Off-media: the path is keyed by the Jellyfin item GUID, so we must
        # resolve it first — same contract as Plex (the dispatcher runs the
        # live lookup + slow-backoff retry until the item is indexed).
        return not self._save_with_media

    def compute_output_paths(
        self,
        bundle: BifBundle,
        server: MediaServer | None,
        item_id: str | None,
    ) -> list[Path]:
        """Return the path of sheet 0 — used for the freshness check.

        Sheet 0 is always present whenever any trickplay output exists for
        this item, so its mtime is a safe stand-in for the whole trickplay
        output's freshness.

        Media-adjacent: derived purely from ``bundle.canonical_path``;
        ``item_id`` is ignored. Off-media: derived from the item GUID +
        the configured Jellyfin config folder; raises :class:`ValueError`
        when the GUID or config folder is missing (the dispatcher routes
        the former into the not-in-library retry queue), or when the server
        reports a trickplay root outside its config folder.
        """
        return [self.current_sheet_dir(bundle.canonical_path, server, item_id) / "0.jpg"]

    def current_sheet_dir(self, canonical_path: str, server: MediaServer | None, item_id: str | None) -> Path:
        """The sheet folder this adapter publishes to for one file, on this server.

        Whatever looks for or removes a preview asks here, so it uses the same folder as the publish.

        Args:
            canonical_path: The video's local path (media-adjacent layout).
            server: The live server; off-media, its plugin says which trickplay folder it uses.
            item_id: The item's GUID (off-media layout).

        Raises:
            ValueError: As :meth:`offmedia_sheet_dir`.
        """
        if self._save_with_media:
            return self.sheet_dir(canonical_path, width=self._width)
        trickplay_root = self._resolve_trickplay_root(server)
        return self.offmedia_sheet_dir(item_id, trickplay_root=trickplay_root, width=self._width)

    def _resolve_trickplay_root(self, server: MediaServer | None) -> str:
        """Prefer the server's plugin-reported trickplay root over the default.

        Falls back to ``self._trickplay_root`` when the server doesn't expose
        a usable string (e.g. ``None``, or a test double's auto-attribute).
        """
        reported = getattr(server, "offmedia_trickplay_root", None) if server is not None else None
        if isinstance(reported, str) and reported.strip():
            return reported
        return self._trickplay_root

    def offmedia_sheet_dir(
        self,
        item_id: str | None,
        *,
        trickplay_root: str | None = None,
        width: int,
        tile_w: int = _TILE_W,
        tile_h: int = _TILE_H,
    ) -> Path:
        """Compute the off-media per-resolution sheet directory.

        Mirrors Jellyfin's ``GetTrickplayDirectory(item, saveWithMedia=false)``
        (``Path.Join(TrickplayPath, id[:2], id)``) plus the
        ``"{width} - {tileW}x{tileH}"`` sub-dir — i.e.
        ``<config>/<trickplay_root>/<id[:2]>/<id>/<width> - <tileW>x<tileH>``.
        Verified against release-10.11.z PathManager.cs#L79 + TrickplayManager.cs#L669.

        Raises:
            ValueError: No config folder or item GUID, or a root outside the config folder.
        """
        if not self._jellyfin_config_folder:
            raise ValueError("off-media Jellyfin trickplay requires a configured jellyfin_config_folder")
        if not item_id:
            raise ValueError("off-media Jellyfin trickplay requires the item GUID")
        guid = normalize_item_guid(item_id)
        return (
            Path(self._jellyfin_config_folder)
            / normalize_trickplay_root(trickplay_root or self._trickplay_root)
            / guid[:2]
            / guid
            / f"{int(width)} - {int(tile_w)}x{int(tile_h)}"
        )

    @staticmethod
    def trickplay_dir(canonical_path: str) -> Path:
        """Compute ``<media_dir>/<basename>.trickplay/`` for ``canonical_path``.

        Mirrors Jellyfin's ``PathManager.GetTrickplayDirectory(item, saveWithMedia=true)``:
        ``Path.Combine(item.ContainingFolderPath, Path.ChangeExtension(item.Path, ".trickplay"))``.
        """
        media_path = Path(canonical_path)
        return media_path.parent / f"{media_path.stem}.trickplay"

    @staticmethod
    def sheet_dir(
        canonical_path: str,
        *,
        width: int,
        tile_w: int = _TILE_W,
        tile_h: int = _TILE_H,
    ) -> Path:
        """Compute the per-resolution sheet directory.

        Mirrors Jellyfin's ``TrickplayManager.GetTrickplayDirectory`` which
        appends ``"{width} - {tileW}x{tileH}"`` to the trickplay directory.
        Static + parameterised so the BIF Viewer + diagnostics can compute
        the path without instantiating an adapter.
        """
        return JellyfinTrickplayAdapter.trickplay_dir(canonical_path) / f"{int(width)} - {int(tile_w)}x{int(tile_h)}"

    def source_stem(self, artifact: Path) -> str:
        """Return ``<basename>`` of a ``<basename>.trickplay`` folder, ``""`` for any other name."""
        return artifact.stem if artifact.suffix == ".trickplay" else ""

    def list_orphans_in_folder(self, folder: Path, live_basenames: set[str]) -> list[Path]:
        """Enumerate ``<stem>.trickplay/`` directories whose source video is gone.

        Returns trickplay directories matching the pattern Jellyfin reads
        — ``<media_dir>/<basename>.trickplay/`` — where ``<basename>`` is
        not in ``live_basenames``. Hidden ``.x.trickplay`` folders are left
        alone.

        Typical case: Radarr upgrades a movie file from
        ``Movie-1080p-TheMrG.mkv`` to ``Movie-2160p-HDSWEB.mkv``. The
        old ``.mkv`` is deleted, but ``Movie-1080p-TheMrG.trickplay/``
        sits next to the new file forever unless something sweeps it.
        This helper returns that orphan path.
        """
        try:
            entries = list(folder.glob("*.trickplay"))
        except OSError:
            return []
        orphans: list[Path] = []
        for path in entries:
            if not path.is_dir():
                continue
            # The glob returns dot names too. This app makes no hidden ``.x.trickplay`` folder, so one isn't
            # ours to delete.
            if path.name.startswith("."):
                continue
            if self.source_stem(path) in live_basenames:
                continue
            orphans.append(path)
        return orphans

    def sweep_stale_write_temps(self, folder: Path) -> list[Path]:
        """Remove the staging and set-aside folders killed publishes left in ``folder``; return the ones removed.

        A set-aside ``.old`` folder is removed, not put back: its name doesn't say which width it held, and while the
        sheet folder is missing the preview counts as missing and is made again.

        Args:
            folder: A folder of media files this adapter writes trickplay folders into.
        """
        return _remove_stale_write_folders(folder, _MEDIA_WRITE_FOLDER)

    def _log_write_denied(self, folder: Path, exc: OSError) -> None:
        """Log how to fix a trickplay folder this app isn't allowed to write to.

        The advice depends on the layout: the default layout writes beside
        the video, off-media writes into Jellyfin's config folder.
        """
        if self._save_with_media:
            target = "media folder"
            read_only_fix = (
                "Jellyfin's default layout stores trickplay beside the video, so mount the media "
                "folder read-write (remove :ro from the Docker volume). Or turn on 'Store trickplay "
                "off the media drive' for this server to write into Jellyfin's data folder instead."
            )
            needed = "write access to the folder containing this media file"
        else:
            target = "Jellyfin config folder"
            read_only_fix = (
                "Off-media trickplay is written into Jellyfin's data folder, so mount the Jellyfin "
                "config folder read-write (remove :ro from the Docker volume)."
            )
            needed = "write access to the Jellyfin config folder (off-media trickplay is written there)"

        log_write_denied(
            exc,
            failed=f"Can't save the Jellyfin preview in {folder}",
            mount=target,
            read_only_fix=read_only_fix,
            denied_fix=(
                f"This app needs {needed}. In Docker, mount that volume read-write (not :ro) "
                "and check that PUID and PGID match the folder's owner."
            ),
        )

    def publish(self, bundle: BifBundle, output_paths: list[Path], item_id: str | None = None) -> None:
        """Pack ``bundle.frame_dir`` JPG frames into Jellyfin tile sheets.

        The write is atomic: tiles go into a sibling ``.<basename>.trickplay.staging/``
        directory, then a rename swaps them into place. Jellyfin's adoption
        path never observes a partial tile set.

        Only this adapter's ``<width> - WxH`` sheet directory is replaced; other
        resolutions Jellyfin or the user generated under ``<basename>.trickplay/``
        are left alone. Rename sequence when the trickplay dir already exists
        (keeps the OLD complete tiles live until the NEW ones are ready)::

            1. os.rename(sheets_dir, .trickplay.old)        # atomic; old survives
            2. os.rename(staging/<sheets>, sheets_dir)      # atomic; new in place
            3. shutil.rmtree(.trickplay.old)                # cleanup

        When it does not exist yet, the whole staging dir is renamed to it.
        Between steps 1 and 2 the sheet dir is missing for microseconds. A
        Jellyfin adoption check hitting that window skips (no dir) and
        our follow-up ``trigger_refresh`` seconds later lands on the
        complete new dir.

        Where the filesystem refuses to rename a folder, the finished sheets are
        copied into place instead (:func:`_copy_sheets_into_place`).

        ``output_paths[0]`` is the sheet-0 path (computed by
        :meth:`compute_output_paths`). All sibling sheets are written
        into the same parent directory. ``item_id`` is accepted for
        interface symmetry with :class:`PlexBundleAdapter` but is not
        used — tiles are written regardless.

        Raises:
            OSError: The sheets couldn't be written. The previous set is kept, or reads as missing when the write
                failed half-way through replacing it, and the staging folder is gone.
        """
        if not output_paths:
            raise ValueError("JellyfinTrickplayAdapter.publish requires the sheet-0 path")
        del item_id  # not used for tile writes; kept in signature for interface symmetry

        sheets_dir = output_paths[0].parent  # <basename>.trickplay/<W> - 10x10
        final_dir = sheets_dir.parent  # <basename>.trickplay
        staging_dir = final_dir.parent / f".{final_dir.name}.staging"
        old_dir = final_dir.parent / f".{final_dir.name}.old"

        frames = sorted(p for p in os.listdir(bundle.frame_dir) if p.lower().endswith(".jpg"))
        if not frames:
            raise RuntimeError(f"No JPG frames found under {bundle.frame_dir}; cannot pack Jellyfin trickplay")

        # An earlier run that was killed may have left its staging folder. Failure to remove it is tolerable: mkdir
        # surfaces the real problem if there is one.
        shutil.rmtree(staging_dir, ignore_errors=True)
        try:
            sheets_written = self._stage_sheets(Path(bundle.frame_dir), frames, staging_dir / sheets_dir.name)
            self._put_in_place(staging_dir, sheets_dir, old_dir)
        finally:
            shutil.rmtree(staging_dir, ignore_errors=True)
        shutil.rmtree(old_dir, ignore_errors=True)
        if not self._save_with_media:
            # The media folder clean-up never visits Jellyfin's data folder, so sweep the one just written into.
            for leftover in _remove_stale_write_folders(final_dir.parent, _OFFMEDIA_WRITE_FOLDER):
                logger.info("Removed {}, left by an interrupted preview write", leftover)

        logger.debug("Jellyfin trickplay published: {} sheet(s) at {}", sheets_written, sheets_dir)

    def _stage_sheets(self, frame_dir: Path, frames: list[str], staged_sheets_dir: Path) -> int:
        """Pack ``frames`` into finished, synced sheets under ``staged_sheets_dir``; return how many."""
        try:
            staged_sheets_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self._log_write_denied(staged_sheets_dir, exc)
            raise
        thumb_w, thumb_h = _tile_size(frame_dir / frames[0], self._width)
        sheets_written = _pack_sheets_into_dir(
            frames=frames,
            frame_dir=frame_dir,
            sheets_dir=staged_sheets_dir,
            thumb_w=thumb_w,
            thumb_h=thumb_h,
            jpeg_quality=self._jpeg_quality,
        )
        # A crash after the rename must leave durable files on disk.
        _fsync_tree(staged_sheets_dir.parent)
        return sheets_written

    def _put_in_place(self, staging_dir: Path, sheets_dir: Path, old_dir: Path) -> None:
        """Move the finished sheets from ``staging_dir`` to ``sheets_dir``, by folder rename where that works."""
        final_dir = sheets_dir.parent
        staged_sheets_dir = staging_dir / sheets_dir.name
        set_aside = False
        # ``os.rename`` is atomic per step on POSIX; the gap between the two is microseconds.
        try:
            if final_dir.exists():
                if sheets_dir.exists():
                    # A set an earlier run couldn't put back. Until here it may have been the only copy.
                    shutil.rmtree(old_dir, ignore_errors=True)
                    os.rename(sheets_dir, old_dir)
                    set_aside = True
                os.rename(staged_sheets_dir, sheets_dir)
            else:
                os.rename(staging_dir, final_dir)
            return
        except OSError as exc:
            logger.warning(
                "Couldn't swap in the new Jellyfin trickplay folder in one step at {} ({}: {}). "
                "Copying the images in one by one instead. Jellyfin may briefly find no preview there.",
                final_dir,
                type(exc).__name__,
                exc,
            )
        if set_aside:
            try:
                os.rename(old_dir, sheets_dir)
            except OSError as exc:
                logger.warning("Couldn't move the previous trickplay from {} back to {}: {}", old_dir, sheets_dir, exc)
        try:
            _copy_sheets_into_place(staged_sheets_dir, sheets_dir)
        except OSError as exc:
            self._log_write_denied(sheets_dir, exc)
            raise


def _remove_stale_write_folders(folder: Path, names: re.Pattern[str]) -> list[Path]:
    """Remove the folders directly in ``folder`` whose whole name matches ``names`` and that no write still uses."""
    try:
        with os.scandir(folder) as entries:
            candidates = [Path(entry.path) for entry in entries if names.fullmatch(entry.name)]
    except OSError:
        return []
    removed: list[Path] = []
    for path in candidates:
        if not _is_stale_write_folder(path):
            continue
        try:
            shutil.rmtree(path)
        except FileNotFoundError:
            continue
        except OSError as exc:
            logger.warning("Couldn't remove {}, left by an interrupted preview write ({}); leaving it", path, exc)
            continue
        removed.append(path)
    return removed


def _is_stale_write_folder(path: Path) -> bool:
    """Whether ``path`` (not followed) is a folder in which nothing has changed for an hour.

    The inode change time counts beside the modified time: renaming the live sheets to ``.old`` keeps their own,
    possibly years old, modified times.
    """

    def unreadable(exc: OSError) -> None:
        raise exc

    try:
        if not stat.S_ISDIR(os.lstat(path).st_mode):
            return False
        last_change = 0.0
        for parent, folders, files in os.walk(path, onerror=unreadable):
            for name in (os.curdir, *folders, *files):
                info = os.lstat(os.path.join(parent, name))
                last_change = max(last_change, info.st_mtime, info.st_ctime)
    except OSError:
        return False
    return is_stale_write(last_change)


def _tile_size(first_frame: Path, width: int) -> tuple[int, int]:
    """The size of every tile in a sheet: exactly ``width`` wide, at the first frame's aspect ratio.

    Jellyfin's player steps ``width`` pixels per column. A frame scaled to fit inside a box comes out narrower than
    that for any picture taller than the box (a 720x576 DVD gives 300x240), and packing it as it is would shift every
    thumbnail after the first.
    """
    with Image.open(first_frame) as img:
        frame_w, frame_h = img.size
    return width, max(1, round(frame_h * width / frame_w))


def _pack_sheets_into_dir(
    *,
    frames: list[str],
    frame_dir: Path,
    sheets_dir: Path,
    thumb_w: int,
    thumb_h: int,
    jpeg_quality: int,
) -> int:
    """Pack ``frames`` into 10x10 JPG sheets under ``sheets_dir``.

    Returns the number of sheets written.
    """
    sheets_written = 0
    for sheet_index in range(math.ceil(len(frames) / _TILES_PER_SHEET)):
        start = sheet_index * _TILES_PER_SHEET
        end = min(start + _TILES_PER_SHEET, len(frames))
        sheet_frames = frames[start:end]

        sheet_image = Image.new("RGB", (thumb_w * _TILE_W, thumb_h * _TILE_H), (0, 0, 0))
        for i, frame_name in enumerate(sheet_frames):
            with Image.open(frame_dir / frame_name) as src:
                # PIL.Image.resize() returns a NEW Image whose lifetime
                # extends past the `with` block; rebinding `src` would
                # leak it. Bind to a separate name and close explicitly.
                if src.size != (thumb_w, thumb_h):
                    tile = src.resize((thumb_w, thumb_h))
                    try:
                        col = i % _TILE_W
                        row = i // _TILE_W
                        sheet_image.paste(tile, (col * thumb_w, row * thumb_h))
                    finally:
                        tile.close()
                else:
                    col = i % _TILE_W
                    row = i // _TILE_W
                    sheet_image.paste(src, (col * thumb_w, row * thumb_h))

        sheet_path = sheets_dir / f"{sheet_index}.jpg"
        sheet_image.save(sheet_path, "JPEG", quality=jpeg_quality)
        sheets_written += 1
    return sheets_written


def _copy_sheets_into_place(staged_sheets_dir: Path, sheets_dir: Path) -> None:
    """Replace the sheets in ``sheets_dir`` file by file, for filesystems that refuse to rename a folder.

    Every new sheet is first copied in under a temporary name, so a full disk or a lost share fails while the old set
    is still untouched. Then the old ``0.jpg`` goes first and the new one arrives last: a set without sheet 0 counts
    as missing, so a swap cut short, even by a kill, is made again and never taken for a finished preview.

    Copied, not moved: what refuses to rename a folder out of staging (a pooled disk with the two on different
    drives) can refuse a file too.

    Args:
        staged_sheets_dir: The complete new set.
        sheets_dir: Where the server reads them; created when missing.

    Raises:
        OSError: A sheet couldn't be copied or replaced. No temporary copy is left behind.
    """
    sheet0_last = sorted(staged_sheets_dir.glob("*.jpg"), key=lambda sheet: int(sheet.stem), reverse=True)
    copies = {sheet.name: sheets_dir / f".{sheet.name}{_SHEET_COPY_SUFFIX}" for sheet in sheet0_last}
    try:
        sheets_dir.mkdir(parents=True, exist_ok=True)
        _remove_sheet_copies(sheets_dir)  # from a copy that was killed
        for sheet in sheet0_last:
            shutil.copyfile(sheet, copies[sheet.name])
        _fsync_tree(sheets_dir)
        (sheets_dir / "0.jpg").unlink(missing_ok=True)
        for old_sheet in sheets_dir.glob("*.jpg"):
            if old_sheet.name not in copies:
                old_sheet.unlink()
        for name, copy in copies.items():
            os.replace(copy, sheets_dir / name)
    except BaseException:
        _remove_sheet_copies(sheets_dir)
        for folder in (sheets_dir, sheets_dir.parent):
            with contextlib.suppress(OSError):
                folder.rmdir()  # goes only when empty: a first publish leaves the media folder as it was
        raise


def _remove_sheet_copies(sheets_dir: Path) -> None:
    for copy in sheets_dir.glob(f".*.jpg{_SHEET_COPY_SUFFIX}"):
        with contextlib.suppress(OSError):
            copy.unlink()


def _fsync_tree(root: Path) -> None:
    """Best-effort fsync of every file + directory under ``root``.

    Ensures a crash after the rename leaves durable files on disk.
    Non-fatal on filesystems without fsync support (e.g. Windows, some
    FUSE mounts): the failure is logged at debug and publish proceeds.
    """
    try:
        for dirpath, _dirnames, filenames in os.walk(root):
            for fname in filenames:
                fp = os.path.join(dirpath, fname)
                try:
                    fd = os.open(fp, os.O_RDONLY)
                    try:
                        os.fsync(fd)
                    finally:
                        os.close(fd)
                except OSError as exc:
                    logger.debug("fsync failed for {}: {}", fp, exc)
            try:
                fd = os.open(dirpath, os.O_RDONLY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            except OSError as exc:
                logger.debug("fsync of dir {} failed: {}", dirpath, exc)
    except OSError as exc:
        logger.debug("fsync tree walk failed under {}: {}", root, exc)
