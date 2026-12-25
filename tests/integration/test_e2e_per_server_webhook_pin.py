"""B2: ``server_id_filter`` pins dispatch to the named server.

End-to-end against live Plex + Jellyfin. Both servers own the same path. ``/api/webhooks/server/<id>`` passes the
id through ``_dispatch_canonical_path`` into ``process_canonical_path``, which these tests call directly: with the
filter only the named server publishes; without it both do. ``test_e2e_full_pipeline.py`` posts to the URL itself.
"""

from __future__ import annotations

import pytest

from media_preview_generator.output.jellyfin_trickplay import JellyfinTrickplayAdapter
from media_preview_generator.processing.multi_server import (
    MultiServerStatus,
    PublisherStatus,
    process_canonical_path,
)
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
@pytest.mark.slow
class TestPerServerUrlPinsDispatch:
    """B2: ``/api/webhooks/server/<id>`` scopes dispatch to one server only."""

    def test_per_server_dispatch_skips_sibling_publishers(self, registry, plex_legacy_config, media_root):
        """Plex+Jellyfin both own the path; per-server URL fires Plex only.

        Without ``server_id_filter`` both publishers would fire — surprising
        given the URL says "this webhook is for *this* server".
        """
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
        assert not trickplay_dir.exists(), (
            f"Per-server URL pinned to Plex created Jellyfin trickplay at {trickplay_dir} — "
            "the server_id_filter wasn't respected."
        )

    def test_universal_url_fires_both_publishers(self, registry, plex_legacy_config, media_root):
        """Sanity: WITHOUT the filter, both publishers fire — i.e. the
        per-server pinning above is a real behaviour change, not the
        default."""
        canonical = str(movie_path(media_root))

        result = process_canonical_path(
            canonical_path=canonical,
            registry=registry,
            config=plex_legacy_config,
            # No server_id_filter — universal /api/webhooks/incoming behaviour.
        )

        assert result.status is MultiServerStatus.PUBLISHED, result.message
        adapters = {p.adapter_name for p in result.publishers}
        assert adapters == {"plex_bundle", "jellyfin_trickplay"}, (
            f"Universal URL should publish to BOTH owners; got {adapters}"
        )

        # Both outputs landed.
        sheets = JellyfinTrickplayAdapter.trickplay_dir(canonical) / "320 - 10x10" / "0.jpg"
        assert sheets.exists(), "Jellyfin trickplay should exist when no filter is set"

    def test_per_server_pin_to_unowned_server_returns_no_owners(
        self, plex_credentials, jellyfin_credentials, plex_legacy_config, media_root, ffmpeg_calls
    ):
        """Pinning to a server that doesn't own the path → NO_OWNERS, not a publish.

        Edge case: the user POSTs a webhook to `/api/webhooks/server/<id>`
        for a file that server doesn't own (because its libraries don't
        cover the path). Expected: clean skip, not a misrouted publish.
        """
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
