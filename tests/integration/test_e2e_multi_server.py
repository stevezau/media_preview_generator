"""End-to-end multi-server tests: one webhook → multiple publishers.

This is the headline feature of the multi-media-server refactor:
processing a file once and fanning the output to every configured
server in their own format. These tests verify it works against a
LIVE Emby + LIVE Plex with one shared media file.
"""

from __future__ import annotations

import pytest

from media_preview_generator.processing.multi_server import (
    MultiServerStatus,
    PublisherStatus,
    process_canonical_path,
)
from media_preview_generator.servers import ServerRegistry
from tests.integration.conftest import decode_bif, emby_server, movie_path, plex_server


@pytest.fixture
def multi_server_registry(emby_credentials, plex_credentials, plex_legacy_config, media_root):
    """Registry containing the live Emby + live Plex, sharing the same media file."""
    return ServerRegistry.from_settings(
        [
            emby_server(emby_credentials, media_root),
            plex_server(plex_credentials, media_root, plex_legacy_config.plex_config_folder),
        ]
    )


@pytest.mark.integration
@pytest.mark.real_plex_server
@pytest.mark.slow
class TestMultiServerFanOut:
    """One webhook, one FFmpeg pass, both Emby sidecar AND Plex bundle BIF land."""

    def test_one_webhook_publishes_to_emby_and_plex(
        self, multi_server_registry, plex_legacy_config, media_root, ffmpeg_calls
    ):
        """The headline test: one process_canonical_path call publishes to BOTH live servers."""
        canonical = movie_path(media_root)
        emby_sidecar = canonical.parent / f"{canonical.stem}-320-5.bif"

        result = process_canonical_path(
            canonical_path=str(canonical),
            registry=multi_server_registry,
            config=plex_legacy_config,
            gpu=None,
            gpu_device_path=None,
        )

        # Both publishers should report PUBLISHED.
        assert result.status is MultiServerStatus.PUBLISHED, result.message
        publisher_status = {p.adapter_name: p.status for p in result.publishers}
        assert publisher_status.get("emby_sidecar") is PublisherStatus.PUBLISHED, publisher_status
        assert publisher_status.get("plex_bundle") is PublisherStatus.PUBLISHED, publisher_status

        # FFmpeg ran exactly ONCE — that's the whole point.
        assert len(ffmpeg_calls) == 1, f"expected 1 FFmpeg call, got {len(ffmpeg_calls)}"

        plex_publisher = next(p for p in result.publishers if p.adapter_name == "plex_bundle")
        plex_bif = plex_publisher.output_paths[0]

        # Both BIFs are real on disk and structurally valid.
        emby_decoded = decode_bif(emby_sidecar)
        assert emby_decoded["image_count"] >= 4
        assert emby_decoded["interval_ms"] == 5000

        plex_decoded = decode_bif(plex_bif)
        assert plex_decoded["image_count"] >= 4
        assert plex_decoded["interval_ms"] == 5000

        # The two BIFs are byte-identical (same FFmpeg pass, same
        # pack settings, same content). This confirms "one pass
        # feeds both" rather than "two passes happened to produce
        # similar output".
        assert emby_sidecar.read_bytes() == plex_bif.read_bytes(), (
            "Emby and Plex BIFs differ — different FFmpeg passes?"
        )

    def test_skip_if_output_exists_doesnt_re_run_ffmpeg(
        self, multi_server_registry, plex_legacy_config, media_root, ffmpeg_calls
    ):
        """Second dispatch with all output present → SKIPPED, no FFmpeg."""
        canonical = str(movie_path(media_root))

        def dispatch():
            return process_canonical_path(
                canonical_path=canonical,
                registry=multi_server_registry,
                config=plex_legacy_config,
                gpu=None,
                gpu_device_path=None,
            )

        first = dispatch()
        assert first.status is MultiServerStatus.PUBLISHED, first.message
        ffmpeg_calls.clear()

        second = dispatch()

        assert ffmpeg_calls == []
        for p in second.publishers:
            assert p.status is PublisherStatus.SKIPPED_OUTPUT_EXISTS, (
                f"{p.adapter_name}: expected SKIPPED, got {p.status}: {p.message}"
            )
        assert second.status is MultiServerStatus.SKIPPED, second.status
