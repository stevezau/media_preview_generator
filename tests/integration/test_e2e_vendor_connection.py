"""Live connection checks that hold for every vendor: connect, list the Movies library, list its items.

Run with::

    pytest -m integration -n 0 --no-cov tests/integration/test_e2e_vendor_connection.py
"""

from __future__ import annotations

import pytest

# Per vendor: the registry fixture, its server id, the credentials fixture and the key holding the server's identity.
_VENDORS = {
    "emby": ("live_registry", "emby-int-1", "emby_credentials", "EMBY_SERVER_ID"),
    "jellyfin": ("jf_registry", "jf-int-1", "jellyfin_credentials", "JELLYFIN_SERVER_ID"),
    "plex": ("plex_registry", "plex-int-1", "plex_credentials", "PLEX_SERVER_ID"),
}

pytestmark = [
    pytest.mark.integration,
    pytest.mark.parametrize(
        "vendor",
        [
            pytest.param("emby", id="emby"),
            pytest.param("jellyfin", id="jellyfin"),
            pytest.param("plex", id="plex", marks=pytest.mark.real_plex_server),
        ],
    ),
]


@pytest.fixture
def server(request, vendor):
    registry_fixture, server_id, _, _ = _VENDORS[vendor]
    return request.getfixturevalue(registry_fixture).get(server_id)


def test_connects_and_identifies(request, server, vendor):
    """The server identifies itself, and the identity captured at setup matches what it reports now.

    That identity is what the webhook router relies on to tell several servers of one vendor apart.
    """
    _, _, credentials_fixture, identity_key = _VENDORS[vendor]
    credentials = request.getfixturevalue(credentials_fixture)
    result = server.test_connection()
    assert result.ok, result.message
    assert result.server_id == credentials[identity_key]


def test_list_libraries_returns_movies(server):
    """The Movies library configured in setup_servers.py is enumerable."""
    names = [lib.name for lib in server.list_libraries()]
    assert "Movies" in names, names


def test_list_items_returns_test_movies(server):
    """The server has scanned the synthetic test fixtures."""
    movies = next((lib for lib in server.list_libraries() if lib.name == "Movies"), None)
    assert movies is not None
    items = list(server.list_items(movies.id))
    assert len(items) >= 1, [i.title for i in items]
