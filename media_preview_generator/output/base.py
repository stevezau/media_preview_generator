"""OutputAdapter interface and shared dataclasses.

An :class:`OutputAdapter` knows how to turn the JPG frames produced by the
worker pool into the file layout a particular media server expects, and where
to write that output on disk. The processing pipeline runs FFmpeg once per
canonical file and fans the result out to every adapter whose owning server
should receive the output.
"""

import errno
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path

from loguru import logger

from ..servers.base import MediaServer
from .plex_hash import SourceFingerprint

# A write touches its temp files and folders as it goes and finishes in seconds, so one untouched this long was left by
# a crash. Younger ones may belong to another worker writing in the same folder right now.
STALE_WRITE_TEMP_SECONDS = 3600


def is_stale_write(last_change: float) -> bool:
    """Whether a temp file or folder last changed at ``last_change`` (epoch seconds) can't belong to a running write."""
    return last_change < time.time() - STALE_WRITE_TEMP_SECONDS


# The errors of a folder that exists and that this app isn't allowed to change.
PERMISSION_ERRNOS = frozenset({errno.EACCES, errno.EPERM})


def failed_writing(exc: OSError, output: Path) -> bool:
    """Whether ``exc`` came from writing ``output``, not from reading what goes into it.

    True when the path it names is ``output``, a folder above it or a file beside it (the temp file it is written
    through).
    """
    if exc.filename is None:
        return False
    failed_path = Path(exc.filename)
    return failed_path in (output, *output.parents) or failed_path.parent == output.parent


def log_write_denied(exc: OSError, *, failed: str, mount: str, read_only_fix: str, denied_fix: str) -> None:
    """Log which mount to change when a write was refused; any other error is left to the caller's own log.

    Args:
        exc: The error the write raised.
        failed: What couldn't be done and where, starting the sentence.
        mount: The folder the user mounts, as it is named to them.
        read_only_fix: What to do when that mount is read-only.
        denied_fix: What to do when this app isn't allowed to write there.
    """
    if exc.errno == errno.EROFS:
        logger.error("{}: the {} is mounted read-only. {} Error: {}", failed, mount, read_only_fix, exc)
    elif exc.errno in PERMISSION_ERRNOS:
        logger.error("{}: permission denied. {} Error: {}", failed, denied_fix, exc)


@dataclass(frozen=True)
class BifBundle:
    """Shared output of the frame-extraction stage.

    Attributes:
        canonical_path: Absolute local path to the source media file. Used by
            adapters to derive sidecar locations next to the media.
        frame_dir: Directory containing the extracted JPG frames (numbered
            ``00001.jpg``, ``00002.jpg``, ...). Adapters that pack BIFs read
            from here; tile-grid adapters compose sheets from these JPGs.
        bif_path: Absolute path to the packed BIF file when one has already
            been generated, or ``None`` if only frames are available.
        frame_interval: Frame interval in seconds used during extraction.
        width: Pixel width of the extracted frames.
        height: Pixel height of the extracted frames.
        frame_count: Total number of frames extracted.
        source_fingerprint: Source identity and change markers captured before
            extraction, checked before publishing to reject replaced media.
    """

    canonical_path: str
    frame_dir: Path
    bif_path: Path | None
    frame_interval: int
    width: int
    height: int
    frame_count: int
    # Owning server's display name, threaded through purely for log
    # attribution in the BIF packing helper (``generate_bif`` prefixes its
    # "Wrote preview file" line with ``[server_display_name]`` so an op
    # reading the log can tell which server's BIF was just written without
    # cross-referencing the next "Publisher result:" line).
    server_display_name: str | None = None
    source_fingerprint: SourceFingerprint | None = None
    # Only bulk scans may take the bundle hash from the server (after a name and size
    # match) instead of reading the file; webhooks and path-only jobs leave this False.
    trust_server_hash: bool = False


class OutputAdapter(ABC):
    """Vendor-specific publisher.

    An adapter is paired with a :class:`MediaServer` at construction; the
    server provides any metadata the adapter needs (bundle hash, item id,
    etc.) and the adapter writes files to the locations that server expects.
    """

    # The output path is derived from the source's content, so an output at that path was made from
    # this content and needs no ``.meta`` note to prove it.
    content_addressed: bool = False

    @property
    @abstractmethod
    def name(self) -> str:
        """Short identifier for logging (e.g. ``"plex_bundle"``)."""

    @abstractmethod
    def needs_server_metadata(self) -> bool:
        """Whether ``compute_output_paths`` requires a live API call.

        Plex and sidecar adapters return ``False`` because their output
        paths can be derived from the local media file.
        """

    @abstractmethod
    def compute_output_paths(
        self,
        bundle: BifBundle,
        server: MediaServer | None,
        item_id: str | None,
    ) -> list[Path]:
        """Return the absolute paths this adapter will write.

        Implementations may return more than one path when the format is
        multi-file (e.g. Jellyfin tile sheets plus a manifest).

        ``server`` is ``None`` when the caller (e.g. the diagnostics
        ``output-status`` endpoint) only needs path computation and
        hasn't built a live client. Adapters that don't actually need
        the server (Emby sidecar, Jellyfin trickplay) accept ``None``
        unconditionally. Plex hashes the local file when it has no server (or the
        bundle isn't trusted to use the server's hash) and also accepts ``None``.
        """

    @abstractmethod
    def publish(self, bundle: BifBundle, output_paths: list[Path], item_id: str | None = None) -> None:
        """Write the bundle's data to ``output_paths``.

        ``output_paths`` is the result of a previous call to
        :meth:`compute_output_paths` and must contain absolute paths. All
        intermediate directories must be created by the implementation.
        ``item_id`` is the same value that was passed to
        :meth:`compute_output_paths`; no current adapter needs it to write.
        """

    def sweep_stale_write_temps(self, folder: Path) -> list[Path]:
        """Remove what interrupted writes of this adapter left in ``folder``; return the paths removed.

        Default removes nothing. An adapter that writes next to the media through a temp file (Emby's sidecar BIFs) or
        a hidden folder (Jellyfin's sheets) removes its own here, by their exact names and only when
        :func:`is_stale_write` says no write can still be using them, never through the generic orphan removal.
        """
        del folder
        return []

    def source_stem(self, artifact: Path) -> str:
        """Return the name, without extension, of the video ``artifact`` was made for.

        The reverse of the name an adapter builds beside the media, so whatever deletes an artifact can check first
        that its video is really gone. ``""`` for a name this adapter doesn't write there, which is the default:
        an adapter that writes elsewhere has no such names.
        """
        del artifact
        return ""

    def list_orphans_in_folder(self, folder: Path, live_basenames: set[str]) -> list[Path]:
        """Return adapter-owned artifact paths in ``folder`` whose source
        media basename is no longer in ``live_basenames``.

        Default returns ``[]`` (no sweep). Adapters that write
        basename-derived sidecars next to the media (Jellyfin's
        ``<basename>.trickplay/``, Emby's ``<basename>-<W>-<I>.bif``)
        override this to enumerate orphans whose source video file
        was renamed away (typical Radarr/Sonarr quality upgrade with a
        different release group / quality suffix).

        ``live_basenames`` contains the *stems* (filename minus
        extension) of all video files currently present in the folder.

        Side-effect-free — caller decides what to do with the returned
        paths. Implementations must NOT touch staging / .old / hidden
        sibling directories used by atomic-swap publishes.
        """
        del folder, live_basenames
        return []
