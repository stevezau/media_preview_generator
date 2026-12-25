"""Smoke test for the /servers HTML page."""

from __future__ import annotations

import pytest

from media_preview_generator.loudness.guard import LOUDNESS_AGENT_VERSION
from media_preview_generator.markers.publishers.plex_db import MIN_PMS_LABEL, NODE_FOR_PMS
from media_preview_generator.version_check import parse_version
from media_preview_generator.voice.guard import VOICE_AGENT_VERSION
from tests.signed_in import sign_in

SHARED_FLASK_APP = "signed_in"


@pytest.fixture
def authenticated_client(client):
    return sign_in(client)


class TestServersPage:
    def test_unauthenticated_redirects_to_login(self, client):
        response = client.get("/servers", follow_redirects=False)
        assert response.status_code == 302
        assert "/login" in response.headers.get("Location", "")

    def test_authenticated_renders(self, authenticated_client):
        response = authenticated_client.get("/servers")
        assert response.status_code == 200
        body = response.get_data(as_text=True)
        # Key landmarks of the rendered page.
        assert "Servers</h1>" in body
        assert "Add server" in body
        # The Webhook & Scanner tab's per-server webhook address.
        assert "/api/webhooks/server/" in body
        assert 'data-type="plex"' in body
        assert 'data-type="emby"' in body
        assert 'data-type="jellyfin"' in body

    def test_the_plex_and_node_versions_it_asks_for_are_the_ones_the_app_enforces(self, authenticated_client):
        # One node number covers loudness on every supported Plex: the highest minimum anything sets.
        loudness_node = max((LOUDNESS_AGENT_VERSION, *NODE_FOR_PMS.values()), key=parse_version)

        body = authenticated_client.get("/servers").get_data(as_text=True)

        assert f"Loudness needs Plex database node {loudness_node} or newer." in body
        assert f"Voice activity needs Plex database node {VOICE_AGENT_VERSION} or newer." in body
        assert f"Needs Plex {MIN_PMS_LABEL} or newer." in body
