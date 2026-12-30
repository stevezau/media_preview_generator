"""End-to-end integration tests against a live Jellyfin container.

Mirrors the Emby + Plex live tests for completeness:

* :class:`JellyfinServer` resolves a path to an item id and back (connecting and listing are
  ``test_e2e_vendor_connection.py``'s).
* :class:`JellyfinTrickplayAdapter` writes valid 10×10 tile sheets
  against a real path (and no manifest: Jellyfin reads the folder layout).
* The Jellyfin webhook plugin's ``ItemAdded`` shape routes through
  the universal endpoint and queues a Job.
"""

from __future__ import annotations

import pytest

from media_preview_generator.output.jellyfin_trickplay import JellyfinTrickplayAdapter
from media_preview_generator.processing.multi_server import process_canonical_path
from media_preview_generator.processing.publish_results import MultiServerStatus, PublisherStatus
from tests.integration.conftest import (
    find_movie,
    jellyfin_server,
    movie_path,
)
from tests.journeys.webhook_client import (
    assert_webhook_queued,
    post_webhook,
)


@pytest.mark.integration
class TestLiveJellyfinConnection:
    def test_resolve_remote_path_to_item_id(self, jf_registry, media_root):
        """The reverse-lookup helper finds the right Jellyfin item id."""
        server = jf_registry.get("jf-int-1")
        # Use the fixture's known path; the helper searches by basename
        # and verifies via parent-dir tail.
        target_path = "/jf-media/Movies/Test Movie H264 (2024)/Test Movie H264 (2024).mkv"
        item_id = server.resolve_remote_path_to_item_id(target_path)
        assert item_id, f"no item id found for {target_path}"

        # Verify by round-tripping through resolve_item_to_remote_path.
        roundtrip = server.resolve_item_to_remote_path(item_id)
        assert roundtrip == target_path, roundtrip


@pytest.mark.integration
class TestLiveJellyfinTrickplay:
    """Real FFmpeg → real trickplay tile sheets in Jellyfin's ``<name>.trickplay/`` layout."""

    def test_trickplay_lands_with_tile_sheets(self, jf_registry, live_config, media_root):
        canonical = str(movie_path(media_root))
        trickplay_dir = JellyfinTrickplayAdapter.trickplay_dir(canonical)

        result = process_canonical_path(
            canonical_path=canonical,
            registry=jf_registry,
            config=live_config,
            gpu=None,
            gpu_device_path=None,
        )
        assert result.status is MultiServerStatus.PUBLISHED, result.message
        published = next(p for p in result.publishers if p.status is PublisherStatus.PUBLISHED)
        assert published.adapter_name == "jellyfin_trickplay"

        # Jellyfin 10.10+ builds its own TrickplayInfo from the sheets; no manifest is written.
        assert not list(trickplay_dir.parent.glob("*-320.json"))
        # Fewer than 100 frames → a single 10x10 sheet, 0.jpg.
        sheets_dir = trickplay_dir / "320 - 10x10"
        assert sheets_dir.is_dir()
        sheets = sorted(f.name for f in sheets_dir.iterdir() if f.suffix == ".jpg")
        assert sheets == ["0.jpg"]
        assert (sheets_dir / "0.jpg").read_bytes()[:2] == b"\xff\xd8"


@pytest.mark.integration
class TestJellyfinNativeWebhook:
    def test_jellyfin_itemadded_payload_queues_a_job(self, jellyfin_credentials, media_root, make_webhook_app):
        """jellyfin-plugin-webhook stock ItemAdded → universal router → queued Job."""
        app = make_webhook_app(jellyfin_server(jellyfin_credentials, media_root))
        movie = find_movie(jellyfin_credentials["JELLYFIN_URL"], jellyfin_credentials["JELLYFIN_ACCESS_TOKEN"], "H264")

        response = post_webhook(
            app,
            {
                "NotificationType": "ItemAdded",
                "ItemId": movie["Id"],
                "ItemType": "Movie",
                "ServerId": jellyfin_credentials["JELLYFIN_SERVER_ID"],
                "ServerName": "Test Jellyfin",
            },
        )
        assert_webhook_queued(
            response, "jellyfin", movie["Path"].replace("/jf-media", str(media_root), 1), sent_path=False
        )
