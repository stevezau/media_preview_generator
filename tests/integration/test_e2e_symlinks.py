"""End-to-end test for symlinked source paths.

Real-world scenario: a user mounts a media volume from a NAS, then
creates symlinks under their library directory pointing into the NAS
mount. Webhooks arrive with the symlink path; the dispatcher must:

* Resolve ownership against the symlink path (not the underlying real
  path), since that's what the user configured library_remote_paths
  to.
* Be able to read the file via the symlink (FFmpeg follows symlinks
  by default).
* Stamp the journal with the underlying source's mtime+size so a
  Sonarr quality upgrade that replaces the link target still triggers
  a regen.
"""

from __future__ import annotations

import struct
from pathlib import Path

import pytest

from media_preview_generator.processing.multi_server import (
    MultiServerStatus,
    PublisherStatus,
    process_canonical_path,
)
from media_preview_generator.servers import ServerRegistry
from tests.integration.conftest import BIF_MAGIC, emby_server, movie_path


@pytest.fixture
def symlinked_media(media_root: Path, tmp_path: Path):
    """Create a library directory whose movie files are symlinks into media_root.

    Returns ``(library_root, symlink_canonical_path)``.
    """
    link_path = movie_path(tmp_path / "library")
    link_path.parent.mkdir(parents=True)
    link_path.symlink_to(movie_path(media_root))
    return tmp_path / "library", link_path


@pytest.fixture
def symlink_registry(emby_credentials, symlinked_media):
    library_root, _ = symlinked_media
    return ServerRegistry.from_settings([emby_server(emby_credentials, library_root)])


@pytest.mark.integration
class TestSymlinkedSourcePath:
    def test_publish_via_symlink_works(self, symlinked_media, symlink_registry, live_config):
        """Canonical path is the symlink; FFmpeg follows it transparently
        and the sidecar lands next to the symlink (not next to the real
        target — the user's library directory layout is preserved).
        """
        _, link_path = symlinked_media
        sidecar = link_path.parent / f"{link_path.stem}-320-5.bif"

        result = process_canonical_path(
            canonical_path=str(link_path),
            registry=symlink_registry,
            config=live_config,
            gpu=None,
            gpu_device_path=None,
        )
        assert result.status is MultiServerStatus.PUBLISHED, result.message
        assert all(p.status is PublisherStatus.PUBLISHED for p in result.publishers)

        # Sidecar landed next to the SYMLINK, not next to the real target.
        assert sidecar.read_bytes()[:8] == BIF_MAGIC

        # Decode count to confirm a real BIF.
        count = struct.unpack("<I", sidecar.read_bytes()[12:16])[0]
        assert count >= 4

    def test_journal_uses_underlying_source_mtime(self, symlinked_media, symlink_registry, live_config):
        """The .meta journal records the real file's mtime+size, not the
        symlink's. So if the user replaces the underlying file (via
        Sonarr upgrade), the journal mismatch correctly triggers regen
        even though the symlink itself didn't change.

        ``os.stat`` follows symlinks by default which is what we want.
        """
        from media_preview_generator.output.journal import _meta_path_for, outputs_fresh_for_source

        _, link_path = symlinked_media
        canonical = str(link_path)
        sidecar = link_path.parent / f"{link_path.stem}-320-5.bif"

        # Initial publish stamps the journal.
        result = process_canonical_path(
            canonical_path=canonical,
            registry=symlink_registry,
            config=live_config,
            gpu=None,
            gpu_device_path=None,
        )
        assert result.status is MultiServerStatus.PUBLISHED
        assert _meta_path_for(sidecar).exists()

        # Journal claims fresh.
        assert outputs_fresh_for_source([sidecar], canonical) is True

        # Replace the underlying file (simulate Sonarr swap).
        real_target = link_path.resolve()
        original = real_target.read_bytes()
        try:
            with real_target.open("ab") as f:
                f.write(b"\x00" * 1024)  # change size + mtime
            # Source no longer matches the journal.
            assert outputs_fresh_for_source([sidecar], canonical) is False, (
                "Journal should detect the underlying source change even via symlink"
            )
        finally:
            # Restore so the source fixture isn't corrupted for other tests.
            real_target.write_bytes(original)
