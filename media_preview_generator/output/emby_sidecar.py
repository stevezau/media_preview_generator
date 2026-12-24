"""Emby sidecar BIF output adapter.

Emby's "Save preview video thumbnails into media folders" feature drops
``{basename}-{width}-{interval}.bif`` next to the source video; the
client picks them up automatically on library scan. Reproducing that
naming exactly means our generated BIFs slot into Emby installations as
if Emby had produced them itself ([forum discussion](
https://emby.media/community/topic/112001-what-is-a-bif-file-and-why-do-all-have-320-10-at-end-of-filename/)).

The output path is derived from the canonical media path plus the
configured width and interval, without server-side metadata.
"""

from __future__ import annotations

import errno
import glob
import os
import re
import stat
from pathlib import Path

from loguru import logger

from ..servers.base import MediaServer
from .base import BifBundle, OutputAdapter, is_stale_write
from .journal import META_TEMP_SUFFIX, _meta_path_for

# ``<basename>-<width>-<interval>.bif``. The basename may hold dashes and numbers of its own, so the last two numbers
# are the size. ASCII digits only: that is all this app writes, and a name with others belongs to someone else.
_SIDECAR_NAME = re.compile(r"(?P<stem>.+)-(?P<width>[0-9]+)-(?P<interval>[0-9]+)\.bif", re.DOTALL)

# Short hashed staging names, with an optional 32-hex UUID for concurrent writes.
# Keep accepting the legacy fixed name so interrupted writes from older releases are swept.
_BIF_TEMP_NAME = re.compile(r"\.[0-9a-f]{16}(?:\.[0-9a-f]{32})?\.bif-tmp")


def parse_sidecar_name(name: str) -> tuple[str, int, int] | None:
    """Take a sidecar file name apart: the reverse of :meth:`EmbyBifAdapter.sidecar_path`.

    Args:
        name: A file name, without its folder.

    Returns:
        ``(basename of the video, width, interval)``, or ``None`` when this app doesn't write such a name.
    """
    match = _SIDECAR_NAME.fullmatch(name)
    return (match["stem"], int(match["width"]), int(match["interval"])) if match else None


class EmbyBifAdapter(OutputAdapter):
    """Publish Emby-style sidecar BIF files alongside the media file.

    Args:
        width: BIF thumbnail width in pixels (Emby's default is 320).
            Encoded into the filename so multiple resolutions can coexist.
        frame_interval: Seconds between frames. Encoded into the filename
            (Emby uses this on its own generation runs too).
        keep_sizes: ``(width, interval)`` pairs other configured Emby servers
            write, whose sidecars a publish must leave alone.
    """

    def __init__(
        self,
        *,
        width: int = 320,
        frame_interval: int = 10,
        keep_sizes: frozenset[tuple[int, int]] = frozenset(),
    ) -> None:
        self._width = int(width)
        self._frame_interval = int(frame_interval)
        self._keep_sizes = frozenset(keep_sizes) | {(self._width, self._frame_interval)}

    @property
    def name(self) -> str:
        return "emby_sidecar"

    def needs_server_metadata(self) -> bool:
        # Sidecar path is derived purely from the canonical media path;
        # no API calls needed before publishing.
        return False

    def compute_output_paths(
        self,
        bundle: BifBundle,
        server: MediaServer | None,
        item_id: str | None,
    ) -> list[Path]:
        """Return ``[<media_dir>/<basename>-<width>-<interval>.bif]``."""
        return [self.sidecar_path(bundle.canonical_path, width=self._width, frame_interval=self._frame_interval)]

    def publish(self, bundle: BifBundle, output_paths: list[Path], item_id: str | None = None) -> None:
        """Pack ``bundle.frame_dir`` into a BIF at the sidecar path.

        Reuses the existing ``generate_bif`` helper so the BIF byte layout
        stays in lockstep with the Plex publisher. The media folder must
        already exist (it does — we only got here because the source file
        is present); we only create missing parent directories defensively
        for unusual mount setups.
        """
        if not output_paths:
            raise ValueError("EmbyBifAdapter.publish requires at least one output path")

        from ..processing.generator import generate_bif
        from .plex_bundle import BifIntervalConfig

        sidecar = output_paths[0]
        # The media folder normally exists, so mkdir succeeds even on a
        # read-only mount; the write error surfaces when the .bif is opened.
        try:
            sidecar.parent.mkdir(parents=True, exist_ok=True)
            generate_bif(
                str(sidecar),
                str(bundle.frame_dir),
                BifIntervalConfig(self._frame_interval, server_display_name=bundle.server_display_name),
            )
        except OSError as exc:
            # Only the sidecar, the file it's written to beside it, or a folder
            # above it gets media-mount advice; a failure reading the frames
            # folder is a different problem.
            failed_path = Path(exc.filename) if exc.filename is not None else None
            if failed_path is None or (
                failed_path not in (sidecar, *sidecar.parents) and failed_path.parent != sidecar.parent
            ):
                raise
            if exc.errno == errno.EROFS:
                logger.error(
                    "Can't save the Emby preview next to the video in {}: the media folder is mounted "
                    "read-only. Emby reads .bif previews from beside the video, so mount the "
                    "media folder read-write (remove :ro from the Docker volume). "
                    "Error: {}",
                    sidecar.parent,
                    exc,
                )
            elif exc.errno in (errno.EACCES, errno.EPERM):
                logger.error(
                    "Can't save the Emby preview next to the video in {}: permission denied. "
                    "Emby reads .bif previews from beside the video, so mount the media folder "
                    "read-write (not :ro) and check that PUID and PGID can write to it. "
                    "Error: {}",
                    sidecar.parent,
                    exc,
                )
            raise

        # Sanity: filename must follow Emby's <basename>-<w>-<i>.bif pattern.
        # If a future caller misuses compute_output_paths and passes a
        # custom path, Emby won't pick it up — log a warning so it's
        # diagnosable in the field.
        if not sidecar.name.endswith(f"-{self._width}-{self._frame_interval}.bif"):
            logger.warning(
                "Saved {}, but Emby only reads previews named '<video-name>-<width>-<interval>.bif', "
                "so it will probably ignore this one. Previews on other servers are fine. Please report it.",
                sidecar.name,
            )

        logger.debug("Emby sidecar BIF written to {}", sidecar)
        self._remove_superseded_sidecars(sidecar, Path(bundle.canonical_path).stem)

    def _remove_superseded_sidecars(self, sidecar: Path, basename: str) -> None:
        """Remove this video's sidecars from an earlier width or interval setting, now that ``sidecar`` replaces them.

        The width and interval are part of the name, so changing the thumbnail interval writes a new file and would
        leave the old one beside the video for Emby to pick from (issue #419). Only a sidecar with our ``.meta``
        journal is removed: one without it is Emby's own, or from before the journal, and isn't ours to delete.
        Only on publish: the folder is being written anyway, while listing it for every already-current file during
        a scan would cost a network round trip each.
        """
        try:
            candidates = list(sidecar.parent.glob(f"{glob.escape(basename)}-*.bif"))
        except OSError:
            return
        for path in candidates:
            parsed = parse_sidecar_name(path.name)
            if parsed is None:
                continue
            stem, width, interval = parsed
            if stem != basename or (width, interval) in self._keep_sizes:
                continue
            meta = _meta_path_for(path)
            if not meta.is_file():
                continue
            try:
                path.unlink()
                meta.unlink(missing_ok=True)
            except OSError as exc:
                logger.warning("Couldn't remove the superseded Emby preview file {}: {}", path, exc)
                continue
            logger.info(
                "Removed {}: an Emby preview file made with an earlier thumbnail interval or width, replaced by {}",
                path.name,
                sidecar.name,
            )

    @staticmethod
    def sidecar_path(canonical_path: str, *, width: int, frame_interval: int) -> Path:
        """Return the sidecar path for the given media path, width and interval.

        The one place the name is built: the adapter publishes to it, and the code that shows, counts or deletes
        previews looks there. :func:`parse_sidecar_name` is its reverse.
        """
        media_path = Path(canonical_path)
        basename = media_path.stem
        return media_path.parent / f"{basename}-{int(width)}-{int(frame_interval)}.bif"

    def source_stem(self, artifact: Path) -> str:
        """Return the video's basename from a sidecar's name or its ``.meta`` note's, ``""`` for any other name."""
        parsed = parse_sidecar_name(artifact.name.removesuffix(".meta"))
        return parsed[0] if parsed else ""

    def list_orphans_in_folder(self, folder: Path, live_basenames: set[str]) -> list[Path]:
        """Enumerate ``<basename>-<W>-<I>.bif`` (and ``.bif.meta``) sidecars
        whose source video is gone.

        Emby's auto-discovery looks for ``<basename>-<width>-<interval>.bif``
        next to each media file. When Radarr/Sonarr upgrades a file with a
        new release-group / quality suffix, the old ``.bif`` (and the
        journal ``.bif.meta`` next to it) sit next to the new file
        unowned. This helper returns both for the caller to delete.

        Returns paths grouped sidecar-then-meta so the caller's removal
        log line order reads naturally. Returns ``[]`` if the folder
        cannot be read. Temp files a crashed write left are swept by
        :meth:`sweep_stale_write_temps`, never by the generic removal.
        """
        try:
            entries = list(folder.glob("*.bif"))
        except OSError:
            return []
        orphans: list[Path] = []
        for path in entries:
            if not path.is_file():
                continue
            # A name that doesn't end in a size is a foreign file: leave it alone.
            stem = self.source_stem(path)
            if not stem or stem in live_basenames:
                continue
            orphans.append(path)
            # Sibling .meta journal — only return it if it actually
            # exists (the journal is best-effort and may be missing).
            meta = _meta_path_for(path)
            if meta.exists():
                orphans.append(meta)
        return orphans

    def sweep_stale_write_temps(self, folder: Path) -> list[Path]:
        """Remove the temp files crashed sidecar writes left in ``folder``; return the ones removed.

        Only :meth:`_stale_write_temps` candidates, each checked again right before its ``os.unlink`` (never a
        recursive or generic removal): anything that has since become a folder, a link or a file written in the last
        hour is left alone. A temp of a live video's sidecar goes too: its next write starts by removing it anyway.

        Args:
            folder: A folder of media files this adapter writes sidecars into.

        Returns:
            The temp files removed.
        """
        removed: list[Path] = []
        for path in self._stale_write_temps(folder):
            if not _is_stale_write_temp(path):
                continue
            try:
                os.unlink(path)
            except FileNotFoundError:
                continue
            except OSError as exc:
                logger.warning("Couldn't remove {}, left by an interrupted preview write ({}); leaving it", path, exc)
                continue
            removed.append(path)
        return removed

    @staticmethod
    def _stale_write_temps(folder: Path) -> list[Path]:
        """Return the regular files in ``folder`` named exactly like a temp of a sidecar or of its ``.meta`` note and
        untouched for an hour.

        Symlinks and folders are skipped whatever their name, as is anything that can't be read.
        """
        temps: list[Path] = []
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    if _is_write_temp_name(entry.name) and _is_stale_write_temp(Path(entry.path)):
                        temps.append(Path(entry.path))
        except OSError:
            return []
        return temps


def _is_write_temp_name(name: str) -> bool:
    """Whether a sidecar write names its temp file like this: the BIF's own, or the one of its ``.meta`` note."""
    if _BIF_TEMP_NAME.fullmatch(name):
        return True
    return name.endswith(META_TEMP_SUFFIX) and parse_sidecar_name(name.removesuffix(META_TEMP_SUFFIX)) is not None


def _is_stale_write_temp(path: Path) -> bool:
    """Whether ``path`` (not followed) is a regular file no write can still be using."""
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode) and is_stale_write(info.st_mtime)
