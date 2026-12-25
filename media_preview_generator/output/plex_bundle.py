"""Plex bundle BIF output adapter.

Translates a frame :class:`BifBundle` into Plex's bundle-hash on-disk layout
and packs the BIF at that location. Plex's expected path structure:

    {plex_config_folder}/Media/localhost/<h0>/<h[1:]>.bundle/Contents/Indexes/index-sd.bif

where ``<h0>`` is the first character of the bundle hash. The hash is calculated
from the local media file, except in bulk scans, where Plex's own per-part hash is
used after a file name and size match. Publishing does not require Plex to be
online or to have indexed the file.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from loguru import logger

from ..servers.base import MediaServer
from ..utils import sanitize_path
from .base import BifBundle, OutputAdapter, failed_writing, log_write_denied
from .plex_hash import calculate_plex_hash, get_source_fingerprint

_BUNDLE_HASH_RE = re.compile(r"[0-9a-f]{40}")


def is_bundle_hash(value: str) -> bool:
    """Whether ``value`` is a Plex bundle hash: exactly 40 hex digits, so it is safe to name a folder after."""
    return _BUNDLE_HASH_RE.fullmatch(value) is not None


class PlexBundleAdapter(OutputAdapter):
    """Publish into Plex's bundle-hash directory structure.

    Args:
        plex_config_folder: Absolute path to the Plex Media Server data root
            (the directory that contains ``Media/localhost/...``).
        frame_interval: BIF frame interval in seconds. Persisted in the BIF
            header so Plex spaces preview frames correctly during scrubbing.
    """

    content_addressed = True

    def __init__(self, plex_config_folder: str, frame_interval: int) -> None:
        self._plex_config_folder = plex_config_folder
        self._frame_interval = int(frame_interval)

    @property
    def name(self) -> str:
        return "plex_bundle"

    def needs_server_metadata(self) -> bool:
        return False

    def compute_output_paths(
        self,
        bundle: BifBundle,
        server: MediaServer | None,
        item_id: str | None,
    ) -> list[Path]:
        """Return the bundle destination derived from the current source file.

        The hash is read from the file, except for bulk scans
        (``bundle.trust_server_hash``): Plex's own hash saves two disk reads per
        file, and is used only when exactly one of its parts has this file's name
        and byte size. Anything else, including a Plex that has no hash yet,
        falls back to reading the file.

        Raises:
            OSError: The source is unreadable or changes during hashing.
        """
        if not self._plex_config_folder:
            raise ValueError(self.destination_problem(server))
        self._validate_source(bundle)
        bundle_hash = self._server_hash(bundle, server, item_id) or calculate_plex_hash(bundle.canonical_path)
        return [self.bundle_bif_path(self._plex_config_folder, bundle_hash)]

    def destination_problem(self, server: MediaServer | None) -> str:
        """``Media/localhost`` must be there: only the folders below it are ever made."""
        del server
        if not self._plex_config_folder:
            return "The Plex config folder isn't set. Set it on the server's Connection tab."
        localhost = os.path.join(self._plex_config_folder, "Media", "localhost")
        if os.path.isdir(localhost):
            return ""
        return (
            f"The Plex config folder has no Media/localhost folder: {localhost}. Check that the folder is mounted "
            "and matches the one on the server's Connection tab."
        )

    @staticmethod
    def _server_hash(bundle: BifBundle, server: MediaServer | None, item_id: str | None) -> str | None:
        """Plex's bundle hash for this exact file, or ``None`` when it can't be trusted."""
        if not (bundle.trust_server_hash and server is not None and item_id):
            return None
        get_parts = getattr(server, "get_bundle_parts", None)
        if get_parts is None:
            return None
        size = (bundle.source_fingerprint or get_source_fingerprint(bundle.canonical_path))[2]
        name = os.path.basename(bundle.canonical_path)
        hashes = {
            h
            for h, remote, part_size in get_parts(item_id, quiet=True)
            if part_size == size and os.path.basename(remote.replace("\\", "/")) == name
        }
        # The hash becomes a directory name under the Plex config folder, so anything but 40 hex digits is distrusted.
        server_hash = hashes.pop() if len(hashes) == 1 else None
        return server_hash if server_hash and is_bundle_hash(server_hash) else None

    def publish(self, bundle: BifBundle, output_paths: list[Path]) -> None:
        """Pack ``bundle.frame_dir`` into a BIF file at the first output path.

        Plex stores exactly one ``index-sd.bif`` per bundle, so we expect
        ``output_paths`` to have a single entry. Parent directories are
        created if missing.
        """
        if not output_paths:
            raise ValueError("PlexBundleAdapter.publish requires at least one output path")

        self._validate_source(bundle)
        if problem := self.destination_problem(None):
            raise FileNotFoundError(problem)
        index_bif = output_paths[0]
        # Delegate the actual byte-packing to the existing helper so we keep a
        # single source of truth for the BIF header layout.
        from ..processing.bif_writer import generate_bif

        try:
            index_bif.parent.mkdir(parents=True, exist_ok=True)
            generate_bif(
                str(index_bif),
                str(bundle.frame_dir),
                frame_interval=self._frame_interval,
                server_display_name=bundle.server_display_name,
                before_publish=lambda: self._validate_source(bundle),
            )
        except OSError as exc:
            if failed_writing(exc, index_bif):
                log_write_denied(
                    exc,
                    failed=f"Can't save the Plex preview in {index_bif.parent}",
                    mount="Plex config folder",
                    read_only_fix=(
                        "Mount it read-write (remove :ro from the Docker volume) and check the path on the "
                        "server's Connection tab."
                    ),
                    denied_fix=(
                        "Mount the Plex config folder read-write (not :ro in Docker), check the path on the "
                        "server's Connection tab, and check that PUID and PGID can write to it."
                    ),
                )
            raise
        logger.debug("Plex BIF written to {}", index_bif)

    @staticmethod
    def bundle_bif_path(plex_config_folder: str, bundle_hash: str) -> Path:
        """Compute ``{plex}/Media/localhost/<h0>/<h[1:]>.bundle/Contents/Indexes/index-sd.bif``.

        Callers that already hold a bundle hash can compute its destination
        without constructing an adapter or contacting Plex.
        """
        bundle_file = sanitize_path(f"{bundle_hash[0]}/{bundle_hash[1:]}.bundle")
        bundle_path = sanitize_path(os.path.join(plex_config_folder, "Media", "localhost", bundle_file))
        indexes_path = sanitize_path(os.path.join(bundle_path, "Contents", "Indexes"))
        return Path(sanitize_path(os.path.join(indexes_path, "index-sd.bif")))
