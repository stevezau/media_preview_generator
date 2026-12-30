"""End-to-end integration tests against a live Plex Media Server container.

Verifies the multi-server stack against a real Plex (started by
``docker-compose.test.yml``):

* :class:`PlexBundleAdapter` writes a real, structurally valid BIF at
  the per-item bundle path (connect and listing are in
  ``test_e2e_vendor_connection.py``).
* The Plex native multipart webhook payload routes through the
  universal endpoint correctly.
* Identity matching via the captured ``server_identity`` works against
  the live Plex's ``machineIdentifier``.

Run with::

    pytest -m integration -n 0 --no-cov tests/integration/test_e2e_plex.py
"""

from __future__ import annotations

import json

import pytest
import requests as _requests

from media_preview_generator.processing.multi_server import process_canonical_path
from media_preview_generator.processing.publish_results import MultiServerStatus, PublisherStatus
from tests.integration.conftest import (
    decode_bif,
    movie_path,
    plex_server,
)
from tests.journeys.webhook_client import (
    WEBHOOK_SECRET,
    assert_webhook_queued,
)


@pytest.mark.integration
@pytest.mark.real_plex_server
class TestLivePlexBundleBif:
    """Real FFmpeg → real Plex bundle BIF at the hash-keyed bundle path."""

    def test_bundle_bif_lands_at_per_item_bundle_path(self, plex_registry, plex_legacy_config, media_root):
        result = process_canonical_path(
            canonical_path=str(movie_path(media_root)),
            registry=plex_registry,
            config=plex_legacy_config,
            gpu=None,
            gpu_device_path=None,
        )

        assert result.status is MultiServerStatus.PUBLISHED, result.message
        published = next(p for p in result.publishers if p.status is PublisherStatus.PUBLISHED)
        assert published.adapter_name == "plex_bundle"
        # Plex bundle BIF lives at:
        #   {plex_config_folder}/Media/localhost/{h0}/{h[1:]}.bundle/Contents/Indexes/index-sd.bif
        bif_path = published.output_paths[0]
        assert bif_path.name == "index-sd.bif"
        assert "Indexes" in str(bif_path)
        assert ".bundle" in str(bif_path)
        # And the bytes are a real BIF.
        decoded = decode_bif(bif_path)
        assert decoded["interval_ms"] == 5000
        assert decoded["image_count"] >= 4


@pytest.mark.integration
@pytest.mark.real_plex_server
class TestPlexNativeMultipartWebhook:
    """Plex's webhook is multipart form data with a JSON ``payload`` field.

    Verify the universal /api/webhooks/incoming endpoint correctly
    classifies it, extracts Server.uuid, and routes via server_identity.
    """

    def test_multipart_payload_classified_as_plex(
        self,
        plex_credentials,
        media_root,
        monkeypatch,
        plex_legacy_config,
        make_webhook_app,
    ):
        """A real Plex-shape multipart webhook resolves to the file and is queued as a Job."""
        app = make_webhook_app(plex_server(plex_credentials, media_root, plex_legacy_config.plex_config_folder))

        # Patch load_config (used by _get_registry to build the legacy Plex
        # client) to point at our test Plex container, otherwise .env
        # leakage takes us to a real Plex on the dev machine.
        monkeypatch.setattr(
            "media_preview_generator.config.load_config",
            lambda *a, **kw: plex_legacy_config,
        )

        # Look up the real ratingKey (= Plex's item id) for the H264 fixture.
        sections_resp = _requests.get(
            f"{plex_credentials['PLEX_URL']}/library/sections/1/all",
            headers={"X-Plex-Token": plex_credentials["PLEX_ACCESS_TOKEN"], "Accept": "application/json"},
            timeout=10,
        )
        sections_resp.raise_for_status()
        videos = sections_resp.json()["MediaContainer"]["Metadata"]
        h264_item = next(v for v in videos if "H264" in v["Media"][0]["Part"][0]["file"])
        rating_key = str(h264_item["ratingKey"])

        # Build the Plex multipart payload — payload field is JSON.
        plex_payload = {
            "event": "library.new",
            "user": False,
            "owner": True,
            "Account": {"id": 1, "title": "test"},
            "Server": {
                "title": "Test Plex",
                "uuid": plex_credentials["PLEX_SERVER_ID"],
            },
            "Player": {},
            "Metadata": {
                "ratingKey": rating_key,
                "title": "Test Movie",
                "type": "movie",
                "librarySectionID": 1,
            },
        }

        client = app.test_client()
        # The Plex webhook is multipart/form-data with a "payload" field.
        response = client.post(
            "/api/webhooks/incoming",
            headers={"X-Auth-Token": WEBHOOK_SECRET},
            data={"payload": json.dumps(plex_payload)},
            content_type="multipart/form-data",
        )

        assert_webhook_queued(response, "plex", str(movie_path(media_root)), sent_path=False)
