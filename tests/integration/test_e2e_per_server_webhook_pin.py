"""B2: ``server_id_filter`` pins dispatch to the named server.

Live Plex + Jellyfin, both owning the same path. ``/api/webhooks/server/<id>`` passes the id down to
``process_canonical_path``, which these tests call directly: with the filter only the named server publishes, without
it both do. The URL itself is covered by ``tests/web/test_webhook_router.py`` and ``test_e2e_full_pipeline.py``.
"""

from __future__ import annotations

import pytest

from media_preview_generator.output.jellyfin_trickplay import JellyfinTrickplayAdapter
from media_preview_generator.processing.multi_server import process_canonical_path
from media_preview_generator.processing.publish_results import MultiServerStatus, PublisherStatus
from media_preview_generator.servers import ServerRegistry
from tests.integration.conftest import jellyfin_server, movie_path, plex_server


@pytest.fixture
def registry(plex_credentials, jellyfin_credentials, plex_legacy_config, media_root):
    """Plex + Jellyfin sharing one Movies library."""
    return ServerRegistry.from_settings(
        [
            plex_server(plex_credentials, media_root, plex_legacy_config.plex_config_folder),
            jellyfin_server(jellyfin_credentials, media_root),
        ]
    )


@pytest.mark.integration
@pytest.mark.real_plex_server
class TestServerIdFilterPinsDispatch:
    """B2: ``server_id_filter`` scopes a dispatch to one server."""

    def test_filtered_dispatch_skips_sibling_publishers(self, registry, plex_legacy_config, media_root):
        """Plex and Jellyfin both own the path; the filter publishes to Plex only."""
        canonical = str(movie_path(media_root))

        result = process_canonical_path(
            canonical_path=canonical,
            registry=registry,
            config=plex_legacy_config,
            server_id_filter="plex-int-1",
        )

        assert result.status is MultiServerStatus.PUBLISHED, result.message
        # ONLY Plex should have published.
        assert len(result.publishers) == 1, (
            f"Expected exactly 1 publisher with server_id_filter='plex-int-1'; "
            f"got {len(result.publishers)}: {[p.adapter_name for p in result.publishers]}"
        )
        plex_pub = result.publishers[0]
        assert plex_pub.adapter_name == "plex_bundle"
        assert plex_pub.server_id == "plex-int-1"
        assert plex_pub.status is PublisherStatus.PUBLISHED

        # Jellyfin trickplay artifacts must NOT exist.
        trickplay_dir = JellyfinTrickplayAdapter.trickplay_dir(canonical)
        assert not trickplay_dir.exists(), f"A dispatch filtered to Plex created Jellyfin trickplay at {trickplay_dir}"

    def test_unfiltered_dispatch_fires_both_publishers(self, registry, plex_legacy_config, media_root):
        """Without the filter both publishers fire, so the pinning above is not the default."""
        canonical = str(movie_path(media_root))

        result = process_canonical_path(
            canonical_path=canonical,
            registry=registry,
            config=plex_legacy_config,
        )

        assert result.status is MultiServerStatus.PUBLISHED, result.message
        adapters = {p.adapter_name for p in result.publishers}
        assert adapters == {"plex_bundle", "jellyfin_trickplay"}, (
            f"An unfiltered dispatch should publish to BOTH owners; got {adapters}"
        )

        # Both outputs landed.
        sheets = JellyfinTrickplayAdapter.trickplay_dir(canonical) / "320 - 10x10" / "0.jpg"
        assert sheets.exists(), "Jellyfin trickplay should exist when no filter is set"

    def test_filter_on_an_unowned_server_returns_no_owners(
        self, plex_credentials, jellyfin_credentials, plex_legacy_config, media_root, ffmpeg_calls
    ):
        """Filtering to a server whose libraries don't cover the path is NO_OWNERS, not a publish elsewhere."""
        # Plex has Movies, Jellyfin has TV Shows only; the webhook targets a Movies file.
        registry = ServerRegistry.from_settings(
            [
                plex_server(plex_credentials, media_root, plex_legacy_config.plex_config_folder),
                jellyfin_server(jellyfin_credentials, media_root, folders=("TV Shows",)),
            ]
        )

        result = process_canonical_path(
            canonical_path=str(movie_path(media_root)),
            registry=registry,
            config=plex_legacy_config,
            server_id_filter="jf-int-1",  # Jellyfin doesn't own Movies
        )

        assert result.status is MultiServerStatus.NO_OWNERS, (
            f"Pinning to a non-owning server should yield NO_OWNERS; got {result.status}"
        )
        assert ffmpeg_calls == [], "Should not invoke FFmpeg when no publisher owns the path"
