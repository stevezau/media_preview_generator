"""Cross-server frame reuse end-to-end against live containers.

Headline scenario the user actually asked about: install Plex, run for a
while, add Jellyfin, then the next webhook for an existing file should
NOT re-extract frames. The Plex BIF stays put (its publisher reports
SKIPPED_OUTPUT_EXISTS); Jellyfin's trickplay is built from cached frames
without invoking FFmpeg.

Once the cache entry has outlived its TTL, the frames are extracted again.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from media_preview_generator.output.jellyfin_trickplay import JellyfinTrickplayAdapter
from media_preview_generator.processing.frame_cache import get_frame_cache
from media_preview_generator.processing.multi_server import process_canonical_path
from media_preview_generator.processing.publish_results import MultiServerStatus, PublisherStatus
from media_preview_generator.servers import ServerRegistry
from tests.integration.conftest import jellyfin_server, movie_path, plex_server


@pytest.fixture
def registries(plex_credentials, jellyfin_credentials, plex_legacy_config, media_root):
    """Plex alone, and Plex with Jellyfin added later, both over one Movies library."""
    plex = plex_server(plex_credentials, media_root, plex_legacy_config.plex_config_folder)
    jellyfin = jellyfin_server(jellyfin_credentials, media_root)
    return ServerRegistry.from_settings([plex]), ServerRegistry.from_settings([plex, jellyfin])


@pytest.mark.integration
@pytest.mark.real_plex_server
class TestCrossServerFrameReuse:
    """The user's headline scenario: 'fire Plex webhook, then Jellyfin webhook later → reuse'."""

    def test_plex_then_jellyfin_within_ttl_reuses_frames(
        self, registries, plex_legacy_config, media_root, ffmpeg_calls
    ):
        """Plex webhook generates BIF + caches frames. Jellyfin webhook
        seconds later (within the 60-minute default TTL) reuses the cache
        — no second FFmpeg pass — and produces a Jellyfin trickplay output.

        The Plex-only registry on call 1 is intentional: it mirrors a real
        install where Plex was added first and processed files alone, then
        Jellyfin was added later and now sees pre-existing canonical paths.
        """
        plex_only, plex_and_jellyfin = registries
        canonical = str(movie_path(media_root))

        # Round 1 — only Plex configured, fires the webhook.
        r1 = process_canonical_path(canonical_path=canonical, registry=plex_only, config=plex_legacy_config)

        assert r1.status is MultiServerStatus.PUBLISHED
        plex_pub = next(p for p in r1.publishers if p.adapter_name == "plex_bundle")
        assert plex_pub.status is PublisherStatus.PUBLISHED
        # First call MUST extract — there's nothing in the cache yet.
        assert plex_pub.frame_source == "extracted"
        assert len(ffmpeg_calls) == 1, f"Round 1: expected 1 FFmpeg call, got {len(ffmpeg_calls)}"

        plex_bif = plex_pub.output_paths[0]
        assert plex_bif.exists(), f"Plex BIF should exist after round 1: {plex_bif}"

        # Round 2 — same canonical path, but now BOTH Plex and Jellyfin own it.
        # Plex's output exists with no source change, so its publisher skips; Jellyfin's
        # doesn't, so the per-publisher path runs and the cache must serve it.
        ffmpeg_calls.clear()
        r2 = process_canonical_path(canonical_path=canonical, registry=plex_and_jellyfin, config=plex_legacy_config)

        assert r2.status is MultiServerStatus.PUBLISHED
        # CRITICAL: no second FFmpeg pass — the cache served us.
        assert len(ffmpeg_calls) == 0, (
            f"Round 2 must not re-extract (cache should hit). FFmpeg ran {len(ffmpeg_calls)} time(s)."
        )

        by_adapter = {p.adapter_name: p for p in r2.publishers}
        assert "plex_bundle" in by_adapter
        assert "jellyfin_trickplay" in by_adapter

        # Plex's existing BIF was preserved (output_existed badge in UI).
        plex2 = by_adapter["plex_bundle"]
        assert plex2.status is PublisherStatus.SKIPPED_OUTPUT_EXISTS
        assert plex2.frame_source == "output_existed"

        # Jellyfin produced fresh trickplay from cached frames (cache_hit badge).
        jelly = by_adapter["jellyfin_trickplay"]
        assert jelly.status is PublisherStatus.PUBLISHED
        assert jelly.frame_source == "cache_hit"

        # Trickplay artifacts on disk.
        sheets_dir = JellyfinTrickplayAdapter.trickplay_dir(canonical) / "320 - 10x10"
        assert sheets_dir.is_dir()
        assert (sheets_dir / "0.jpg").exists()

    def test_ttl_expiry_forces_reextraction(self, registries, plex_legacy_config, media_root, ffmpeg_calls):
        """A webhook after the cached frames have outlived the default one-hour limit extracts again."""
        plex_only, plex_and_jellyfin = registries
        canonical = str(movie_path(media_root))

        # Round 1 — fires Plex, populates the cache.
        process_canonical_path(canonical_path=canonical, registry=plex_only, config=plex_legacy_config)
        assert len(ffmpeg_calls) == 1, "Round 1 must extract"

        cache = get_frame_cache()
        assert cache._entries, "Round 1 must cache its frames"
        for key, entry in cache._entries.items():
            cache._entries[key] = replace(entry, cached_at=entry.cached_at - 3601)

        # Drop the Plex BIF so its skip_if_exists doesn't short-circuit.
        # We're testing that the *cache* expires; if the publisher's
        # output is still there, we never reach the cache lookup.
        # The Plex bundle lives in the Plex config folder, not next to the video.
        [bundle_bif] = Path(plex_legacy_config.plex_config_folder).rglob("index-sd.bif")
        bundle_bif.unlink()

        # Round 2 with Jellyfin added — cache must miss (TTL expired) →
        # FFmpeg must run again to serve both publishers.
        ffmpeg_calls.clear()
        r2 = process_canonical_path(canonical_path=canonical, registry=plex_and_jellyfin, config=plex_legacy_config)

        assert len(ffmpeg_calls) == 1, (
            f"Round 2 should re-extract after TTL expiry. FFmpeg ran {len(ffmpeg_calls)} time(s)."
        )
        jelly = next(p for p in r2.publishers if p.adapter_name == "jellyfin_trickplay")
        assert jelly.frame_source == "extracted", "post-TTL Jellyfin must be 'extracted', not 'cache_hit'"
