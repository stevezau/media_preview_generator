"""OutputAdapter interface and shared dataclasses.

An :class:`OutputAdapter` knows how to turn the JPG frames produced by the
worker pool into the file layout a particular media server expects, and where
to write that output on disk. The processing pipeline runs FFmpeg once per
canonical file and fans the result out to every adapter whose owning server
should receive the output.
"""

import errno
import os
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path

from loguru import logger

from ..servers.base import MediaServer
from .plex_hash import SourceFileChangedError, SourceFingerprint, get_source_fingerprint, same_source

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
        source_fingerprint: Source identity and change markers captured before
            extraction, checked before publishing to reject replaced media.
    """

    canonical_path: str
    frame_dir: Path
    # Owning server's display name, threaded through purely for log
    # attribution in the BIF packing helper (``generate_bif`` prefixes its
    # "Wrote preview file" line with ``[server_display_name]`` so an op
    # reading the log can tell which server's BIF was just written without
    # cross-referencing the publisher's own log lines).
    server_display_name: str | None = None
    source_fingerprint: SourceFingerprint | None = None
    # Only bulk scans may take the bundle hash from the server (after a name and size
    # match) instead of reading the file; webhooks and path-only jobs leave this False.
    trust_server_hash: bool = False

    @classmethod
    def for_lookup(
        cls,
        canonical_path: str,
        *,
        source_fingerprint: SourceFingerprint | None = None,
        trust_server_hash: bool = False,
    ) -> "BifBundle":
        """A bundle with no frames, for :meth:`OutputAdapter.compute_output_paths` alone."""
        return cls(
            canonical_path=canonical_path,
            frame_dir=Path(os.devnull),
            source_fingerprint=source_fingerprint,
            trust_server_hash=trust_server_hash,
        )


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
        multi-file (Jellyfin's tile sheets; only the first is returned).

        ``server`` is ``None`` when the caller (e.g. the diagnostics
        ``output-status`` endpoint) only needs path computation and
        hasn't built a live client. Adapters that don't actually need
        the server (Emby sidecar, Jellyfin trickplay) accept ``None``
        unconditionally. Plex hashes the local file when it has no server (or the
        bundle isn't trusted to use the server's hash) and also accepts ``None``.
        """

    @abstractmethod
    def publish(self, bundle: BifBundle, output_paths: list[Path]) -> None:
        """Write the bundle's data to ``output_paths``.

        ``output_paths`` is the result of a previous call to
        :meth:`compute_output_paths` and must contain absolute paths. All
        intermediate directories must be created by the implementation.
        Implementations call :meth:`_validate_source` just before the new
        output replaces the old one.
        """

    @staticmethod
    def _validate_source(bundle: BifBundle) -> None:
        """Refuse to put a preview in place for a file that was replaced since its thumbnails were made.

        Raises:
            SourceFileChangedError: The file's size or modification time differs from ``bundle.source_fingerprint``.
            OSError: The file can't be read.
        """
        if bundle.source_fingerprint is not None and not same_source(
            get_source_fingerprint(bundle.canonical_path), bundle.source_fingerprint
        ):
            raise SourceFileChangedError(f"Media source changed before publishing: {bundle.canonical_path}")

    def destination_problem(self, server: MediaServer | None) -> str:
        """Why the folder this adapter writes into on this server can't be used, or "" when it can.

        Asked before FFmpeg runs, so a broken folder fails only its own server, and again before a publish, so no
        folder tree is ever built inside an empty mount point. An adapter that writes beside the video has nothing
        to check.
        """
        del server
        return ""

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

    def made_here(self, artifact: Path) -> list[Path]:
        """The parts of ``artifact``, one of :meth:`list_orphans_in_folder`'s, that carry this app's note.

        Only those may be deleted: the rest may be the server's own previews. ``[artifact]`` when all of it does.
        """
        del artifact
        return []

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
