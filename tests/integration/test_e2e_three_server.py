"""Three-server end-to-end: Plex + Emby + Jellyfin sharing one media file.

The user-facing pitch: process a file once, fan it out to every
configured server in their format. Verified here against three live
containers — one webhook drives one FFmpeg pass, three publishers
write three different output formats at three different paths — and a
server whose libraries don't cover the file, or that is disabled, is
left out.
"""

from __future__ import annotations

import pytest

from media_preview_generator.output.jellyfin_trickplay import JellyfinTrickplayAdapter
from media_preview_generator.processing.multi_server import process_canonical_path
from media_preview_generator.processing.publish_results import MultiServerStatus, PublisherStatus
from media_preview_generator.servers import ServerRegistry
from tests.integration.conftest import decode_bif_count, emby_server, jellyfin_server, movie_path, plex_server


@pytest.fixture
def three_server_registry(emby_credentials, plex_credentials, jellyfin_credentials, plex_legacy_config, media_root):
    """Registry with all three live servers sharing the same media file."""
    return ServerRegistry.from_settings(
        [
            emby_server(emby_credentials, media_root),
            plex_server(plex_credentials, media_root, plex_legacy_config.plex_config_folder),
            jellyfin_server(jellyfin_credentials, media_root),
        ]
    )


@pytest.mark.integration
@pytest.mark.real_plex_server
class TestThreeServerFanOut:
    """The headline scenario: Plex + Emby + Jellyfin all configured, sharing media."""

    def test_one_webhook_publishes_to_all_three_servers(
        self, three_server_registry, plex_legacy_config, media_root, ffmpeg_calls
    ):
        """One process_canonical_path call → all three servers' outputs land. ONE FFmpeg pass."""
        canonical = movie_path(media_root)
        emby_sidecar = canonical.parent / f"{canonical.stem}-320-5.bif"
        trickplay_dir = JellyfinTrickplayAdapter.trickplay_dir(str(canonical))

        result = process_canonical_path(
            canonical_path=str(canonical),
            registry=three_server_registry,
            config=plex_legacy_config,
            gpu=None,
            gpu_device_path=None,
        )

        assert result.status is MultiServerStatus.PUBLISHED, result.message

        # All three publishers reported.
        publisher_statuses = {p.adapter_name: p.status for p in result.publishers}
        assert publisher_statuses == {
            "emby_sidecar": PublisherStatus.PUBLISHED,
            "plex_bundle": PublisherStatus.PUBLISHED,
            "jellyfin_trickplay": PublisherStatus.PUBLISHED,
        }, publisher_statuses

        # FFmpeg ran exactly ONCE.
        assert len(ffmpeg_calls) == 1, f"expected 1 FFmpeg call across 3 publishers, got {len(ffmpeg_calls)}"

        plex_publisher = next(p for p in result.publishers if p.adapter_name == "plex_bundle")
        plex_bif = plex_publisher.output_paths[0]
        sheets_dir = trickplay_dir / "320 - 10x10"

        # Emby sidecar BIF.
        assert decode_bif_count(emby_sidecar) >= 4

        # Plex bundle BIF at the hash-keyed bundle path.
        assert plex_bif.name == "index-sd.bif"
        assert decode_bif_count(plex_bif) >= 4

        # Jellyfin trickplay tile sheets (no manifest: Jellyfin reads the folder layout).
        assert sheets_dir.is_dir()
        assert (sheets_dir / "0.jpg").exists()

        # Emby + Plex BIFs are byte-identical (same FFmpeg pass).
        assert emby_sidecar.read_bytes() == plex_bif.read_bytes(), (
            "Emby and Plex BIFs differ — one of them re-ran FFmpeg"
        )

    def test_partial_ownership_only_owning_servers_publish(
        self,
        emby_credentials,
        plex_credentials,
        jellyfin_credentials,
        plex_legacy_config,
        media_root,
    ):
        """Some libraries don't cover the path → those servers skip cleanly.

        Configure Emby with Movies enabled but Plex with TV-only and
        Jellyfin disabled. Fire a webhook for a Movies file → only
        Emby should publish.
        """
        registry = ServerRegistry.from_settings(
            [
                emby_server(emby_credentials, media_root),
                plex_server(plex_credentials, media_root, plex_legacy_config.plex_config_folder, folders=("TV Shows",)),
                jellyfin_server(jellyfin_credentials, media_root, enabled=False, libraries=[], path_mappings=[]),
            ]
        )
        canonical = movie_path(media_root)

        result = process_canonical_path(
            canonical_path=str(canonical),
            registry=registry,
            config=plex_legacy_config,
            gpu=None,
            gpu_device_path=None,
        )

        assert result.status is MultiServerStatus.PUBLISHED, result.message
        # Only emby should be in the publisher list — Plex's library
        # doesn't cover /Movies, and Jellyfin is disabled outright.
        publisher_ids = {p.server_id for p in result.publishers}
        assert publisher_ids == {"emby-int-1"}, publisher_ids

        assert (canonical.parent / f"{canonical.stem}-320-5.bif").exists()
