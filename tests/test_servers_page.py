"""Smoke test for the /servers HTML page."""

from __future__ import annotations

import pytest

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
