"""The Plex bundle layout: ``{plex}/Media/localhost/{h0}/{h[1:]}.bundle/Contents/Indexes/index-sd.bif``.

A drift in any part of it, or in the hash of a small or a large file, makes Plex show no preview. The Emby and
Jellyfin layouts are pinned in ``tests/test_output_emby_sidecar.py`` and ``tests/test_output_jellyfin_trickplay.py``.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from media_preview_generator.output.base import BifBundle
from media_preview_generator.output.plex_bundle import PlexBundleAdapter


def _bundle(canonical_path: str) -> BifBundle:
    """Minimal BifBundle for path-derivation tests (no real frames needed)."""
    return BifBundle(
        canonical_path=canonical_path,
        frame_dir=Path("/dev/null"),
        bif_path=None,
        frame_interval=10,
        width=320,
        height=180,
        frame_count=0,
    )


# ---------------------------------------------------------------------------
# Plex bundle adapter
# ---------------------------------------------------------------------------


class TestPlexBundleAdapterPathLayout:
    """Plex's expected path:
    ``{plex}/Media/localhost/{h0}/{h[1:]}.bundle/Contents/Indexes/index-sd.bif``

    Pins the exact filesystem layout Plex Media Server reads. A drift in
    ANY component (folder name, filename, hash split) silently breaks every
    Plex install.
    """

    def test_static_helper_produces_canonical_layout(self):
        """``PlexBundleAdapter.bundle_bif_path`` is public so other code
        (the orchestrator's enumeration prefetch) can compute paths
        without an adapter instance. Pin the exact byte string.
        """
        path = PlexBundleAdapter.bundle_bif_path(
            plex_config_folder="/config/plex",
            bundle_hash="abcdef0123456789",
        )
        # Exact layout: first hash char becomes the leading subfolder; the
        # remaining 15 chars form the bundle directory's prefix.
        assert str(path) == "/config/plex/Media/localhost/a/bcdef0123456789.bundle/Contents/Indexes/index-sd.bif", (
            f"Plex bundle layout drifted from what Plex Media Server reads: {path}"
        )

    @pytest.mark.parametrize(
        ("payload", "expected_suffix"),
        [
            (b"abc", "3/a9993e364706816aba3e25717850c26c9cd0d89d.bundle/Contents/Indexes/index-sd.bif"),
            (b"x" * 65536, "f/3e85d3b5d67e0aec9077bfb95e3d0379c338cdf.bundle/Contents/Indexes/index-sd.bif"),
        ],
        ids=["small-file-signature", "64-kib-hash"],
    )
    def test_local_source_defines_layout_without_server_metadata(self, tmp_path, payload, expected_suffix):
        media = tmp_path / "Test (2024).mkv"
        media.write_bytes(payload)
        adapter = PlexBundleAdapter(plex_config_folder="/config/plex", frame_interval=10)

        paths = adapter.compute_output_paths(_bundle(str(media)), server=None, item_id=None)

        assert paths == [Path("/config/plex/Media/localhost") / expected_suffix]
