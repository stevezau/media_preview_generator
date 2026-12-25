"""Edge-case integration tests against the live Emby + Plex stack.

Covers:
* One publisher's write fails while the other publishes.
* A Plex item id the server doesn't know falls back to the file's own hash.
* server_identity disambiguation with two Emby entries.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from media_preview_generator.output.jellyfin_trickplay import JellyfinTrickplayAdapter
from media_preview_generator.processing.multi_server import (
    MultiServerStatus,
    PublisherStatus,
    process_canonical_path,
)
from media_preview_generator.servers import ServerRegistry
from tests.integration.conftest import (
    emby_server,
    find_movie,
    movie_path,
)
from tests.journeys.webhook_client import (
    post_webhook,
)


@pytest.mark.integration
@pytest.mark.slow
class TestPartialFailure:
    """One publisher fails; the others still succeed."""

    def test_jellyfin_failure_does_not_block_emby(self, emby_credentials, media_root, live_config):
        """Jellyfin's trickplay write fails; Emby publish still wins.

        Media-adjacent trickplay never needs the Jellyfin server (the layout comes from the path), so an
        unreachable server alone no longer fails it. A file where the staging folder goes makes the write fail.
        """
        dead_jellyfin = {
            "id": "jelly-dead",
            "type": "jellyfin",
            "name": "Dead Jellyfin",
            "enabled": True,
            "url": "http://127.0.0.1:1",  # nothing listens here
            "auth": {"method": "api_key", "api_key": "doesntmatter"},
            "libraries": [{"id": "movies", "name": "Movies", "remote_paths": ["/jf-media/Movies"], "enabled": True}],
            "path_mappings": [{"remote_prefix": "/jf-media", "local_prefix": str(media_root)}],
            "output": {"adapter": "jellyfin_trickplay", "width": 320, "frame_interval": 5},
        }
        registry = ServerRegistry.from_settings([emby_server(emby_credentials, media_root), dead_jellyfin])

        canonical = movie_path(media_root)
        emby_sidecar = canonical.parent / f"{canonical.stem}-320-5.bif"
        trickplay_dir = JellyfinTrickplayAdapter.trickplay_dir(str(canonical))
        blocker = trickplay_dir.parent / f".{trickplay_dir.name}.staging"
        shutil.rmtree(blocker, ignore_errors=True)
        blocker.write_text("not a directory")

        try:
            result = process_canonical_path(
                canonical_path=str(canonical),
                registry=registry,
                config=live_config,
                gpu=None,
                gpu_device_path=None,
            )

            # At least one publisher succeeded → overall PUBLISHED.
            assert result.status is MultiServerStatus.PUBLISHED, result.message
            statuses = {p.adapter_name: p.status for p in result.publishers}
            assert statuses.get("emby_sidecar") is PublisherStatus.PUBLISHED
            assert statuses.get("jellyfin_trickplay") is PublisherStatus.FAILED, statuses
            # The Emby BIF still landed.
            assert emby_sidecar.exists()
        finally:
            blocker.unlink(missing_ok=True)


@pytest.mark.integration
@pytest.mark.real_plex_server
class TestPlexItemItDoesntKnow:
    """A Plex item id the live server doesn't know: the bundle path comes from hashing the file itself."""

    def test_an_unknown_item_id_falls_back_to_the_files_own_hash(self, plex_credentials, media_root, tmp_path):
        from media_preview_generator.output import BifBundle, PlexBundleAdapter
        from media_preview_generator.output.plex_hash import calculate_plex_hash
        from media_preview_generator.servers.plex import PlexServer

        config = MagicMock()
        config.plex_url = plex_credentials["PLEX_URL"]
        config.plex_token = plex_credentials["PLEX_ACCESS_TOKEN"]
        config.plex_timeout = 60
        config.plex_verify_ssl = True
        config.plex_libraries = ["Movies"]
        config.plex_library_ids = None

        server = PlexServer(config, server_id="plex-int-1", name="Test Plex")
        adapter = PlexBundleAdapter(plex_config_folder=str(tmp_path), frame_interval=5)
        source = movie_path(media_root)
        bundle = BifBundle(
            canonical_path=str(source),
            frame_dir=Path("."),
            bif_path=None,
            frame_interval=5,
            width=320,
            height=180,
            frame_count=0,
            trust_server_hash=True,
        )
        # 999999 = a Plex ratingKey that doesn't exist in this library.
        [path] = adapter.compute_output_paths(bundle, server, item_id="999999")

        assert path == adapter.bundle_bif_path(str(tmp_path), calculate_plex_hash(str(source)))
        # A lookup that never reached Plex ends in the same file hash, so prove the live server was asked.
        assert server._connect().machineIdentifier == plex_credentials["PLEX_SERVER_ID"]


@pytest.mark.integration
class TestServerIdentityDisambiguation:
    """Two Emby configs pointing at the same live container — server_identity matching wins."""

    def test_inbound_webhook_with_matching_identity_routes_correctly(
        self, emby_credentials, media_root, make_webhook_app
    ):
        """Two Emby entries with different settings ids, only one with the live server's ``server_identity``.

        An inbound Emby webhook with that Server.Id must go to that entry.
        """
        from media_preview_generator.web.jobs import get_job_manager

        other = emby_server(
            emby_credentials,
            media_root,
            id="emby-B",
            name="Other Emby",
            url="http://127.0.0.1:9999",  # dead URL
            auth={"method": "api_key", "api_key": "x"},
            server_identity="totally-different-server-id",
            libraries=[],
            path_mappings=[],
        )
        app = make_webhook_app(emby_server(emby_credentials, media_root, id="emby-A"), other)
        movie = find_movie(emby_credentials["EMBY_URL"], emby_credentials["EMBY_ACCESS_TOKEN"], "H264")

        response = post_webhook(
            app,
            {
                "Event": "library.new",
                "Item": {"Id": movie["Id"]},
                "Server": {"Id": emby_credentials["EMBY_SERVER_ID"]},
            },
        )

        # Webhooks queue a job (202) since delays came to every route (#340); the job's
        # owner is what the identity match decided.
        assert response.status_code == 202, response.get_data(as_text=True)
        body = response.get_json()
        assert body["kind"] == "emby"
        job = get_job_manager().get_job(body["job_id"])
        assert job is not None
        assert job.server_id == "emby-A"
