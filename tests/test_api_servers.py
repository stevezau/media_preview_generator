"""Tests for the read-only multi-server API (``/api/servers``)."""

from __future__ import annotations

from unittest.mock import PropertyMock, patch

import pytest

from media_preview_generator.servers.jellyfin import JellyfinServer
from media_preview_generator.web.settings_manager import get_settings_manager

SHARED_FLASK_APP = True


def _seed_media_servers(servers: list[dict]) -> None:
    """Write the given list to settings.json's ``media_servers`` key."""
    sm = get_settings_manager()
    sm.set("media_servers", servers)


def _read_media_servers() -> list[dict]:
    """Read back settings.json's ``media_servers`` key."""
    return get_settings_manager().get("media_servers") or []


class TestChapterThumbnailSettings:
    def _seed(self):
        _seed_media_servers(
            [
                {
                    "id": "plex-chapters",
                    "type": "plex",
                    "name": "Plex",
                    "enabled": True,
                    "url": "http://plex:32400",
                    "auth": {"token": "test-token"},
                    "output": {},
                    "markers": {"enabled": False},
                }
            ]
        )

    @pytest.mark.parametrize("enabled", [True, False])
    def test_boolean_round_trips_without_enabling_markers(self, client, auth_headers, enabled):
        self._seed()

        response = client.put(
            "/api/servers/plex-chapters",
            headers=auth_headers,
            json={"output": {"chapter_thumbnails": enabled}},
        )

        assert response.status_code == 200
        stored = _read_media_servers()[0]
        assert stored["output"]["chapter_thumbnails"] is enabled
        assert stored["markers"]["enabled"] is False
        public = client.get("/api/servers", headers=auth_headers).get_json()["servers"][0]
        assert public["output"]["chapter_thumbnails"] is enabled

    @pytest.mark.parametrize("invalid", ["false", "true", 0, 1, None, [], {}])
    def test_non_boolean_rejected_even_without_config_folder(self, client, auth_headers, invalid):
        self._seed()

        response = client.put(
            "/api/servers/plex-chapters",
            headers=auth_headers,
            json={"output": {"chapter_thumbnails": invalid}},
        )

        assert response.status_code == 400
        assert response.get_json()["error"] == "output.chapter_thumbnails must be a boolean"
        assert "chapter_thumbnails" not in _read_media_servers()[0]["output"]

    def test_unrelated_save_keeps_default_off(self, client, auth_headers):
        self._seed()

        response = client.put("/api/servers/plex-chapters", headers=auth_headers, json={"name": "Renamed Plex"})

        assert response.status_code == 200
        assert _read_media_servers()[0]["output"].get("chapter_thumbnails", False) is False


class TestListServers:
    def test_empty_when_no_servers_configured(self, client, auth_headers):
        response = client.get("/api/servers", headers=auth_headers)
        assert response.status_code == 200
        assert response.get_json() == {"servers": []}

    def test_returns_configured_servers(self, client, auth_headers):
        _seed_media_servers(
            [
                {
                    "id": "plex-default",
                    "type": "plex",
                    "name": "Home Plex",
                    "enabled": True,
                    "url": "http://plex:32400",
                    "auth": {"method": "token", "token": "supersecret"},
                    "libraries": [
                        {
                            "id": "1",
                            "name": "Movies",
                            "remote_paths": ["/m"],
                            "enabled": True,
                        }
                    ],
                }
            ]
        )

        response = client.get("/api/servers", headers=auth_headers)
        assert response.status_code == 200
        data = response.get_json()
        assert len(data["servers"]) == 1
        server = data["servers"][0]
        assert server["id"] == "plex-default"
        assert server["type"] == "plex"
        assert server["url"] == "http://plex:32400"

    def test_redacts_token(self, client, auth_headers):
        _seed_media_servers(
            [
                {
                    "id": "plex-default",
                    "type": "plex",
                    "name": "Plex",
                    "enabled": True,
                    "url": "http://plex:32400",
                    "auth": {"method": "token", "token": "should-be-hidden"},
                }
            ]
        )

        response = client.get("/api/servers", headers=auth_headers)
        server = response.get_json()["servers"][0]
        assert server["auth"]["token"] == "***REDACTED***"
        assert server["auth"]["method"] == "token"

    def test_redacts_emby_api_key_and_password(self, client, auth_headers):
        _seed_media_servers(
            [
                {
                    "id": "emby-1",
                    "type": "emby",
                    "name": "Emby",
                    "enabled": True,
                    "url": "http://emby:8096",
                    "auth": {
                        "method": "password",
                        "access_token": "secret-token",
                        "api_key": "secret-key",
                        "password": "secret-password",
                    },
                }
            ]
        )

        response = client.get("/api/servers", headers=auth_headers)
        server = response.get_json()["servers"][0]
        assert server["auth"]["access_token"] == "***REDACTED***"
        assert server["auth"]["api_key"] == "***REDACTED***"
        assert server["auth"]["password"] == "***REDACTED***"

    def test_skips_servers_with_unknown_type(self, client, auth_headers):
        _seed_media_servers(
            [
                {"id": "plex", "type": "plex", "name": "P", "url": "http://p"},
                {"id": "kodi", "type": "kodi", "name": "K", "url": "http://k"},
            ]
        )
        response = client.get("/api/servers", headers=auth_headers)
        ids = [s["id"] for s in response.get_json()["servers"]]
        assert ids == ["plex"]


class TestGetServer:
    def test_returns_individual_server(self, client, auth_headers):
        _seed_media_servers(
            [
                {
                    "id": "plex-default",
                    "type": "plex",
                    "name": "Home Plex",
                    "enabled": True,
                    "url": "http://plex:32400",
                    "auth": {"token": "secret"},
                }
            ]
        )

        response = client.get("/api/servers/plex-default", headers=auth_headers)
        assert response.status_code == 200
        server = response.get_json()
        assert server["id"] == "plex-default"
        assert server["auth"]["token"] == "***REDACTED***"

    def test_404_when_server_id_missing(self, client, auth_headers):
        _seed_media_servers([])
        response = client.get("/api/servers/nope", headers=auth_headers)
        assert response.status_code == 404


class TestPathOwners:
    def test_diagnoses_ownership(self, client, auth_headers):
        _seed_media_servers(
            [
                {
                    "id": "plex-default",
                    "type": "plex",
                    "name": "Plex",
                    "enabled": True,
                    "url": "http://plex:32400",
                    "auth": {},
                    "libraries": [
                        {
                            "id": "1",
                            "name": "Movies",
                            "remote_paths": ["/data/movies"],
                            "enabled": True,
                        }
                    ],
                }
            ]
        )

        response = client.get(
            "/api/servers/owners",
            headers=auth_headers,
            query_string={"path": "/data/movies/Foo (2024)/Foo (2024).mkv"},
        )
        assert response.status_code == 200
        data = response.get_json()
        assert data["path"].endswith(".mkv")
        owners = data["owners"]
        assert len(owners) == 1
        assert owners[0]["server_id"] == "plex-default"
        assert owners[0]["library_name"] == "Movies"

    def test_returns_empty_when_no_owners(self, client, auth_headers):
        _seed_media_servers(
            [
                {
                    "id": "plex",
                    "type": "plex",
                    "name": "P",
                    "enabled": True,
                    "url": "http://p",
                    "auth": {},
                    "libraries": [
                        {
                            "id": "1",
                            "name": "Movies",
                            "remote_paths": ["/data/movies"],
                            "enabled": True,
                        }
                    ],
                }
            ]
        )
        response = client.get(
            "/api/servers/owners",
            headers=auth_headers,
            query_string={"path": "/elsewhere/Foo.mkv"},
        )
        assert response.status_code == 200
        assert response.get_json()["owners"] == []

    def test_400_when_path_missing(self, client, auth_headers):
        response = client.get("/api/servers/owners", headers=auth_headers)
        assert response.status_code == 400


class TestRefreshLibraries:
    def test_404_when_server_missing(self, client, auth_headers):
        _seed_media_servers([])
        response = client.post(
            "/api/servers/nope/refresh-libraries",
            headers=auth_headers,
        )
        assert response.status_code == 404

    def test_jellyfin_refresh_succeeds(self, client, auth_headers, monkeypatch):
        # Jellyfin now ships a real client; the refresh route accepts it.
        from media_preview_generator.servers import Library
        from media_preview_generator.servers.jellyfin import JellyfinServer

        _seed_media_servers(
            [
                {
                    "id": "jelly-1",
                    "type": "jellyfin",
                    "name": "Jellyfin",
                    "enabled": True,
                    "url": "http://jellyfin:8096",
                    "auth": {"method": "api_key", "api_key": "k"},
                }
            ]
        )

        def fake_list_libraries(self):
            return [Library(id="1", name="Movies", remote_paths=("/jf/movies",), enabled=True)]

        monkeypatch.setattr(JellyfinServer, "list_libraries", fake_list_libraries)

        # The route also probes identity when the entry has no
        # server_identity yet. Left unmocked that was a REAL outbound
        # request to http://jellyfin:8096, retried internally — 5s of
        # wall-clock in a unit test, and the slowest test in the suite by
        # 25x. Under load it was the first thing to blow the 30s per-test
        # timeout, which is how it turned into an intermittent CI failure
        # rather than just a slow test.
        from media_preview_generator.servers import ConnectionResult

        def fake_test_connection(self):
            return ConnectionResult(ok=True, server_id="jf-server-id", server_name="Jellyfin", message="ok")

        monkeypatch.setattr(JellyfinServer, "test_connection", fake_test_connection)

        response = client.post(
            "/api/servers/jelly-1/refresh-libraries",
            headers=auth_headers,
        )
        assert response.status_code == 200
        assert response.get_json()["count"] == 1
        # The probe result is persisted, so webhook auto-routing can match
        # this server later.
        stored = _read_media_servers()[0]
        assert stored["server_identity"] == "jf-server-id"

    def test_persists_libraries_and_preserves_enabled_toggle(self, client, auth_headers, monkeypatch):
        from media_preview_generator.servers import Library

        _seed_media_servers(
            [
                {
                    "id": "plex-default",
                    "type": "plex",
                    "name": "Plex",
                    "enabled": True,
                    "url": "http://plex:32400",
                    "auth": {"token": "t"},
                    "libraries": [
                        # User had previously disabled Movies; refresh must
                        # preserve that.
                        {
                            "id": "1",
                            "name": "Movies",
                            "remote_paths": ["/old"],
                            "enabled": False,
                        }
                    ],
                }
            ]
        )

        # Avoid touching real plexapi; stub list_libraries on the live client.
        from media_preview_generator.servers.plex import PlexServer

        def fake_list_libraries(self):
            return [
                Library(id="1", name="Movies", remote_paths=("/data/movies",), enabled=True),
                Library(id="2", name="TV Shows", remote_paths=("/data/tv",), enabled=True),
            ]

        monkeypatch.setattr(PlexServer, "list_libraries", fake_list_libraries)

        response = client.post(
            "/api/servers/plex-default/refresh-libraries",
            headers=auth_headers,
        )
        assert response.status_code == 200

        data = response.get_json()
        assert data["count"] == 2
        libs_by_id = {lib["id"]: lib for lib in data["libraries"]}
        # Existing user toggle preserved.
        assert libs_by_id["1"]["enabled"] is False
        # New library defaults to whatever the server reported (here True).
        assert libs_by_id["2"]["enabled"] is True
        # remote_paths were updated.
        assert libs_by_id["1"]["remote_paths"] == ["/data/movies"]

        # Settings snapshot persisted.
        settings = get_settings_manager()
        persisted = settings.get("media_servers")[0]["libraries"]
        assert {lib["id"] for lib in persisted} == {"1", "2"}

    def test_502_when_server_unreachable(self, client, auth_headers, monkeypatch):
        _seed_media_servers(
            [
                {
                    "id": "plex-default",
                    "type": "plex",
                    "name": "Plex",
                    "enabled": True,
                    "url": "http://plex:32400",
                    "auth": {"token": "t"},
                }
            ]
        )

        from media_preview_generator.servers.plex import PlexServer

        def boom(self):
            raise RuntimeError("network down")

        monkeypatch.setattr(PlexServer, "list_libraries", boom)

        response = client.post(
            "/api/servers/plex-default/refresh-libraries",
            headers=auth_headers,
        )
        assert response.status_code == 502

    @staticmethod
    def _seed_one(server_type: str, libraries: list[dict]) -> None:
        _seed_media_servers(
            [
                {
                    "id": "srv-1",
                    "type": server_type,
                    "name": "Home Server",
                    "enabled": True,
                    "url": "http://server:8096",
                    "auth": {"method": "api_key", "api_key": "k", "token": "t"},
                    "server_identity": "known",
                    "libraries": libraries,
                }
            ]
        )

    @staticmethod
    def _server_answers(monkeypatch, sections: list | Exception) -> None:
        """Each server's own answer to the library list request, below its client."""
        from unittest.mock import MagicMock

        from media_preview_generator.servers.emby import EmbyServer
        from media_preview_generator.servers.jellyfin import JellyfinServer
        from media_preview_generator.servers.plex import PlexServer

        def answer(*_args, **_kwargs):
            if isinstance(sections, Exception):
                raise sections
            plex_or_response = MagicMock()
            plex_or_response.library.sections.return_value = sections
            plex_or_response.json.return_value = sections
            return plex_or_response

        monkeypatch.setattr(PlexServer, "connect", answer)
        for cls in (EmbyServer, JellyfinServer):
            monkeypatch.setattr(cls, "_request", answer)

    SAVED = [
        {"id": "1", "name": "Movies", "remote_paths": ["/m"], "enabled": True},
        {"id": "2", "name": "Kids", "remote_paths": ["/k"], "enabled": False},
    ]

    def test_a_refresh_learns_the_kinds_and_leaves_a_photo_library_off(self, client, auth_headers, monkeypatch):
        """A switch saved without the kind was no choice for a Photo library; one saved with it is."""
        from unittest.mock import MagicMock

        saved = [
            {"id": "1", "name": "1", "remote_paths": [], "enabled": True},
            {"id": "2", "name": "2", "remote_paths": [], "enabled": False},
            {"id": "5", "name": "5", "remote_paths": [], "enabled": True},
            {"id": "6", "name": "Drone", "remote_paths": [], "enabled": True, "kind": "photo"},
        ]
        self._seed_one("plex", saved)
        kinds = {"1": "movie", "2": "episode", "5": "photo", "6": "photo"}
        self._server_answers(
            monkeypatch,
            [MagicMock(key=key, title=f"L{key}", locations=[f"/{key}"], METADATA_TYPE=k) for key, k in kinds.items()],
        )

        response = client.post("/api/servers/srv-1/refresh-libraries", headers=auth_headers)

        assert response.status_code == 200
        libraries = _read_media_servers()[0]["libraries"]
        assert {lib["id"]: lib["kind"] for lib in libraries} == kinds
        assert {lib["id"]: lib["enabled"] for lib in libraries} == {"1": True, "2": False, "5": False, "6": True}

    @pytest.mark.parametrize("server_type", ["plex", "emby", "jellyfin"])
    def test_a_server_that_cant_answer_keeps_the_saved_list(self, client, auth_headers, monkeypatch, server_type):
        self._seed_one(server_type, self.SAVED)
        self._server_answers(monkeypatch, ConnectionError("connection refused"))

        response = client.post("/api/servers/srv-1/refresh-libraries", headers=auth_headers)

        assert response.status_code == 502
        assert response.get_json()["error"] == (
            "Couldn't read the libraries of Home Server, so the saved list is kept: connection refused"
        )
        assert _read_media_servers()[0]["libraries"] == self.SAVED

    @pytest.mark.parametrize("server_type", ["plex", "emby", "jellyfin"])
    def test_a_server_whose_libraries_were_all_deleted_clears_the_list(
        self, client, auth_headers, monkeypatch, server_type
    ):
        self._seed_one(server_type, self.SAVED)
        self._server_answers(monkeypatch, [])

        response = client.post("/api/servers/srv-1/refresh-libraries", headers=auth_headers)

        assert response.status_code == 200
        assert response.get_json()["count"] == 0
        assert _read_media_servers()[0]["libraries"] == []


# ---------------------------------------------------------------------------
# CRUD endpoints
# ---------------------------------------------------------------------------


class TestCreateServer:
    def test_creates_emby_server_and_assigns_id(self, client, auth_headers):
        response = client.post(
            "/api/servers",
            headers=auth_headers,
            json={
                "type": "emby",
                "name": "Test Emby",
                "url": "http://emby:8096",
                "auth": {"method": "api_key", "api_key": "secret"},
            },
        )
        assert response.status_code == 201
        body = response.get_json()
        assert body["type"] == "emby"
        assert body["name"] == "Test Emby"
        assert body["id"]  # generated server-side
        # Returned auth is redacted.
        assert body["auth"]["api_key"] == "***REDACTED***"

        # Persisted to settings.
        servers = get_settings_manager().get("media_servers")
        assert any(s["id"] == body["id"] for s in servers)

    def test_400_when_type_missing(self, client, auth_headers):
        response = client.post(
            "/api/servers",
            headers=auth_headers,
            json={"name": "X", "url": "http://x"},
        )
        assert response.status_code == 400

    def test_400_when_unknown_type(self, client, auth_headers):
        response = client.post(
            "/api/servers",
            headers=auth_headers,
            json={"type": "kodi", "name": "K", "url": "http://k"},
        )
        assert response.status_code == 400

    def test_400_when_name_missing(self, client, auth_headers):
        response = client.post(
            "/api/servers",
            headers=auth_headers,
            json={"type": "emby", "url": "http://emby"},
        )
        assert response.status_code == 400

    def test_400_when_url_missing(self, client, auth_headers):
        response = client.post(
            "/api/servers",
            headers=auth_headers,
            json={"type": "emby", "name": "Emby"},
        )
        assert response.status_code == 400

    def test_plex_multi_add_persists_server_identity_from_discovery(self, client, auth_headers, tmp_path):
        """Plex multi-server auto-discovery: each server posts its
        ``server_identity`` (plex.tv ``clientIdentifier``) directly,
        without a separate connection-test probe. Verifies the
        identity round-trips into media_servers so the webhook router
        can disambiguate later."""
        # plex_config_folder validation requires the directory to exist on
        # disk — the dev box has /config/plex but CI doesn't, so use a
        # tmp_path-backed dir that resolves the same way in both envs.
        plex_config = tmp_path / "plex_config"
        plex_config.mkdir()
        plex_token = "shared-oauth-token"
        for ms in [
            {
                "name": "Plex Home",
                "url": "http://192.168.1.5:32400",
                "machine_id": "machine-A",
            },
            {
                "name": "Plex Office",
                "url": "https://office.example.com",
                "machine_id": "machine-B",
            },
        ]:
            response = client.post(
                "/api/servers",
                headers=auth_headers,
                json={
                    "type": "plex",
                    "name": ms["name"],
                    "url": ms["url"],
                    "auth": {"method": "token", "token": plex_token},
                    "server_identity": ms["machine_id"],
                    "output": {
                        "adapter": "plex_bundle",
                        "plex_config_folder": str(plex_config),
                        "frame_interval": 10,
                    },
                },
            )
            assert response.status_code == 201, response.get_data(as_text=True)

        # Both persisted with distinct identities.
        servers = [s for s in get_settings_manager().get("media_servers") if s["type"] == "plex"]
        identities = {s["server_identity"] for s in servers}
        assert "machine-A" in identities
        assert "machine-B" in identities
        # Both share the same auth token (single OAuth → multiple servers).
        tokens = {s["auth"]["token"] for s in servers}
        assert tokens == {plex_token}

    def test_409_when_id_collides(self, client, auth_headers):
        _seed_media_servers(
            [
                {
                    "id": "fixed-id",
                    "type": "emby",
                    "name": "Existing",
                    "enabled": True,
                    "url": "http://emby",
                    "auth": {},
                }
            ]
        )
        response = client.post(
            "/api/servers",
            headers=auth_headers,
            json={
                "id": "fixed-id",
                "type": "jellyfin",
                "name": "New",
                "url": "http://jelly",
            },
        )
        # The body must identify the conflict and the failed write must not mutate the existing server.
        assert response.status_code == 409
        body = response.get_json() or {}
        assert "error" in body or "message" in body, (
            f"409 must surface a useful error message, not an empty body: {body!r}"
        )
        # Existing emby server must not have been overwritten by the failed write.
        existing = next(s for s in get_settings_manager().get("media_servers") if s["id"] == "fixed-id")
        assert existing["type"] == "emby", (
            f"failed POST silently mutated the existing server's type to {existing['type']!r}"
        )
        assert existing["name"] == "Existing"
        assert existing["url"] == "http://emby"


class TestCreateServerDefaultsFrameInterval:
    """Issue #238 — creating a server without ``output.frame_interval`` must
    default it to the user's current global ``thumbnail_interval``, not the
    hardcoded 10.

    Previously, a Jellyfin/Emby server added through the per-server modal
    with no explicit ``frame_interval`` in the payload was persisted with
    ``frame_interval`` missing from ``output``. The six read sites then
    fell back to literal 10 regardless of what the user had configured
    globally -- the exact configuration the user's settings.json exhibited
    live (see plan write-up).
    """

    def test_emby_server_defaults_frame_interval_from_global(self, client, auth_headers):
        # User's global is 5.
        get_settings_manager().update({"thumbnail_interval": 5})

        response = client.post(
            "/api/servers",
            headers=auth_headers,
            json={
                "type": "emby",
                "name": "Emby",
                "url": "http://emby:8096",
                "auth": {"method": "api_key", "api_key": "secret"},
                # NOTE: no "output" / no "frame_interval".
            },
        )
        assert response.status_code == 201, response.get_data(as_text=True)

        body = response.get_json()
        # The persisted entry must have frame_interval=5 (not 10, the old
        # hardcoded default). Asserting on the persisted record rather than
        # the API response so a "redacted response" regression can't mask
        # the underlying storage state.
        servers = get_settings_manager().get("media_servers")
        created = next(s for s in servers if s["id"] == body["id"])
        assert created["output"]["frame_interval"] == 5, (
            f"server created with global thumbnail_interval=5 must inherit it; "
            f"got frame_interval={created['output'].get('frame_interval')!r}"
        )

    def test_jellyfin_server_defaults_frame_interval_from_global(self, client, auth_headers):
        """Same shape as the Emby row but for Jellyfin — different ``type``
        means the validation branch differs (no _validate_plex_output) so
        the create-flow default still must populate from global.

        Together with the Emby + Plex rows, this completes the
        per-server-type matrix the .claude/rules/testing.md "cover the
        matrix" rule calls out — an earlier bug showed that testing
        one server type and not the others is exactly how a per-type
        bug ships.
        """
        get_settings_manager().update({"thumbnail_interval": 4})

        response = client.post(
            "/api/servers",
            headers=auth_headers,
            json={
                "type": "jellyfin",
                "name": "Jellyfin",
                "url": "http://jellyfin:8096",
                "auth": {"method": "api_key", "api_key": "secret"},
                # No "output" / no "frame_interval".
            },
        )
        assert response.status_code == 201, response.get_data(as_text=True)

        body = response.get_json()
        servers = get_settings_manager().get("media_servers")
        created = next(s for s in servers if s["id"] == body["id"])
        assert created["output"]["frame_interval"] == 4, (
            f"jellyfin server created with global thumbnail_interval=4 must inherit it; "
            f"got frame_interval={created['output'].get('frame_interval')!r}"
        )

    def test_plex_server_defaults_frame_interval_from_global(self, client, auth_headers, tmp_path):
        """Plex create path runs through ``_validate_plex_output`` in addition
        to the generic validator — this row pins that the frame_interval
        default-from-global still kicks in for the Plex branch.

        Plex requires a real ``plex_config_folder`` to satisfy the bundle
        publisher's validation; the test creates a tmp_path-backed dir
        so the test runs in both CI and dev environments.
        """
        plex_config = tmp_path / "plex_config"
        plex_config.mkdir()
        get_settings_manager().update({"thumbnail_interval": 6})

        response = client.post(
            "/api/servers",
            headers=auth_headers,
            json={
                "type": "plex",
                "name": "Plex",
                "url": "http://plex:32400",
                "auth": {"method": "token", "token": "secret-tok"},
                "output": {
                    "adapter": "plex_bundle",
                    "plex_config_folder": str(plex_config),
                    # NOTE: no "frame_interval" — must default from global.
                },
            },
        )
        assert response.status_code == 201, response.get_data(as_text=True)

        body = response.get_json()
        servers = get_settings_manager().get("media_servers")
        created = next(s for s in servers if s["id"] == body["id"])
        assert created["output"]["frame_interval"] == 6, (
            f"plex server created with global thumbnail_interval=6 must inherit it; "
            f"got frame_interval={created['output'].get('frame_interval')!r}"
        )

    def test_explicit_frame_interval_in_payload_wins_over_global(self, client, auth_headers):
        """If a script/client explicitly POSTs frame_interval=N, that wins over
        the global. The per-server override is still allowed."""
        get_settings_manager().update({"thumbnail_interval": 5})

        response = client.post(
            "/api/servers",
            headers=auth_headers,
            json={
                "type": "jellyfin",
                "name": "Jellyfin",
                "url": "http://jellyfin:8096",
                "auth": {"method": "api_key", "api_key": "secret"},
                "output": {"adapter": "jellyfin_trickplay", "frame_interval": 3},
            },
        )
        assert response.status_code == 201, response.get_data(as_text=True)

        body = response.get_json()
        servers = get_settings_manager().get("media_servers")
        created = next(s for s in servers if s["id"] == body["id"])
        assert created["output"]["frame_interval"] == 3, (
            "explicit frame_interval in request payload must be preserved verbatim"
        )


class TestUpdateServer:
    def test_jellyfin_off_media_output_keys_round_trip(self, client, auth_headers):
        """The off-media UI writes ``output.save_with_media`` +
        ``output.jellyfin_config_folder``; both must survive a PUT and land in
        settings.json. Guards against a future whitelist silently dropping them."""
        _seed_media_servers(
            [
                {
                    "id": "j1",
                    "type": "jellyfin",
                    "name": "Jelly",
                    "enabled": True,
                    "url": "http://jellyfin",
                    "auth": {"api_key": "k"},
                    "output": {"width": 320},
                }
            ]
        )
        response = client.put(
            "/api/servers/j1",
            headers=auth_headers,
            json={
                "output": {
                    "width": 320,
                    "save_with_media": False,
                    "jellyfin_config_folder": "/jellyfin-config",
                }
            },
        )
        assert response.status_code == 200
        servers = get_settings_manager().get("media_servers")
        assert servers[0]["output"]["save_with_media"] is False
        assert servers[0]["output"]["jellyfin_config_folder"] == "/jellyfin-config"
        assert servers[0]["output"]["width"] == 320

    def test_renames_server(self, client, auth_headers):
        _seed_media_servers(
            [
                {
                    "id": "s1",
                    "type": "emby",
                    "name": "Old Name",
                    "enabled": True,
                    "url": "http://emby",
                    "auth": {"api_key": "k"},
                }
            ]
        )
        response = client.put(
            "/api/servers/s1",
            headers=auth_headers,
            json={"name": "New Name"},
        )
        assert response.status_code == 200
        assert response.get_json()["name"] == "New Name"
        # Other fields untouched.
        servers = get_settings_manager().get("media_servers")
        assert servers[0]["url"] == "http://emby"
        assert servers[0]["auth"]["api_key"] == "k"

    def test_redacted_auth_does_not_clobber_secret(self, client, auth_headers):
        _seed_media_servers(
            [
                {
                    "id": "s1",
                    "type": "emby",
                    "name": "Emby",
                    "enabled": True,
                    "url": "http://emby",
                    "auth": {"api_key": "real-secret"},
                }
            ]
        )
        # Client GETs the redacted form, edits 'name', sends it all back.
        response = client.put(
            "/api/servers/s1",
            headers=auth_headers,
            json={
                "name": "Renamed",
                "auth": {"api_key": "***REDACTED***"},
            },
        )
        assert response.status_code == 200
        # Real secret preserved despite the redacted echo.
        servers = get_settings_manager().get("media_servers")
        assert servers[0]["auth"]["api_key"] == "real-secret"

    def test_id_field_immutable(self, client, auth_headers):
        _seed_media_servers(
            [
                {
                    "id": "s1",
                    "type": "emby",
                    "name": "Emby",
                    "enabled": True,
                    "url": "http://emby",
                    "auth": {},
                }
            ]
        )
        response = client.put(
            "/api/servers/s1",
            headers=auth_headers,
            json={"id": "hacked-id", "name": "X"},
        )
        assert response.status_code == 200
        servers = get_settings_manager().get("media_servers")
        assert servers[0]["id"] == "s1"  # unchanged

    def test_404_when_unknown_id(self, client, auth_headers):
        response = client.put(
            "/api/servers/missing",
            headers=auth_headers,
            json={"name": "X"},
        )
        assert response.status_code == 404

    def test_exclude_paths_round_trip(self, client, auth_headers, tmp_path):
        """PUT exclude_paths persists, GET surfaces them, second PUT preserves
        when omitted from the payload."""
        local_dir = tmp_path / "media"
        local_dir.mkdir()
        _seed_media_servers(
            [
                {
                    "id": "s1",
                    "type": "emby",
                    "name": "Emby",
                    "enabled": True,
                    "url": "http://emby",
                    "auth": {"api_key": "k"},
                    "exclude_paths": [],
                }
            ]
        )

        # First PUT — set two rules, one path-prefix and one regex.
        rules = [
            {"value": str(local_dir), "type": "path"},
            {"value": r".*\.iso$", "type": "regex"},
        ]
        response = client.put(
            "/api/servers/s1",
            headers=auth_headers,
            json={"exclude_paths": rules},
        )
        assert response.status_code == 200
        servers = get_settings_manager().get("media_servers")
        assert servers[0]["exclude_paths"] == rules

        # GET returns the same rules.
        response = client.get("/api/servers/s1", headers=auth_headers)
        assert response.status_code == 200
        assert response.get_json()["exclude_paths"] == rules

        # Second PUT without exclude_paths must preserve them, not wipe.
        response = client.put(
            "/api/servers/s1",
            headers=auth_headers,
            json={"name": "Renamed Emby"},
        )
        assert response.status_code == 200
        servers = get_settings_manager().get("media_servers")
        assert servers[0]["exclude_paths"] == rules

    def test_400_when_exclude_paths_regex_invalid(self, client, auth_headers):
        _seed_media_servers(
            [
                {
                    "id": "s1",
                    "type": "emby",
                    "name": "Emby",
                    "enabled": True,
                    "url": "http://emby",
                    "auth": {"api_key": "k"},
                }
            ]
        )
        response = client.put(
            "/api/servers/s1",
            headers=auth_headers,
            json={"exclude_paths": [{"value": "[unclosed", "type": "regex"}]},
        )
        assert response.status_code == 400
        body = response.get_json()
        assert "regex" in body["error"].lower()

    def test_400_when_path_mapping_local_prefix_missing(self, client, auth_headers, tmp_path):
        _seed_media_servers(
            [
                {
                    "id": "s1",
                    "type": "emby",
                    "name": "Emby",
                    "enabled": True,
                    "url": "http://emby",
                    "auth": {"api_key": "k"},
                }
            ]
        )
        nonexistent = tmp_path / "nope-not-here"
        response = client.put(
            "/api/servers/s1",
            headers=auth_headers,
            json={
                "path_mappings": [{"plex_prefix": "/data", "local_prefix": str(nonexistent), "webhook_prefixes": []}]
            },
        )
        assert response.status_code == 400
        assert "does not exist" in response.get_json()["error"]

    def test_put_accepts_modern_remote_prefix_path_mapping(self, client, auth_headers, tmp_path):
        """Persisted path_mappings use ``remote_prefix`` (modern multi-vendor key).

        Without this support, any PUT/PATCH to a server saved with the
        modern key would 400 even when the body is unchanged — since
        the validator re-runs against the existing path_mappings.
        Repro of the bug: GET → PUT round trip on a server with
        ``remote_prefix``-shaped mappings.
        """
        local_dir = tmp_path / "media"
        local_dir.mkdir()
        _seed_media_servers(
            [
                {
                    "id": "e1",
                    "type": "emby",
                    "name": "Emby",
                    "enabled": True,
                    "url": "http://emby",
                    "auth": {"api_key": "k"},
                    "path_mappings": [{"remote_prefix": "/em-media", "local_prefix": str(local_dir)}],
                }
            ]
        )

        # Touching only a non-mapping field used to fail because the
        # existing remote_prefix mappings would re-validate as missing.
        response = client.put(
            "/api/servers/e1",
            headers=auth_headers,
            json={"name": "Emby Renamed"},
        )
        assert response.status_code == 200, response.get_json()
        assert response.get_json()["name"] == "Emby Renamed"

        # Sending an explicit remote_prefix payload also succeeds.
        response = client.put(
            "/api/servers/e1",
            headers=auth_headers,
            json={"path_mappings": [{"remote_prefix": "/em-media2", "local_prefix": str(local_dir)}]},
        )
        assert response.status_code == 200, response.get_json()

    def test_400_when_plex_config_folder_missing(self, client, auth_headers, tmp_path):
        _seed_media_servers(
            [
                {
                    "id": "p1",
                    "type": "plex",
                    "name": "Plex",
                    "enabled": True,
                    "url": "http://plex:32400",
                    "auth": {"method": "token", "token": "t"},
                    "output": {"adapter": "plex_bundle", "plex_config_folder": "/plex"},
                }
            ]
        )
        bogus = tmp_path / "nope-not-here-either"
        response = client.put(
            "/api/servers/p1",
            headers=auth_headers,
            json={"output": {"adapter": "plex_bundle", "plex_config_folder": str(bogus)}},
        )
        assert response.status_code == 400
        assert "does not exist" in response.get_json()["error"]

    def test_save_preserves_health_dismissals_managed_by_separate_endpoint(self, client, auth_headers):
        """Issue #237 regression: dismissals set via
        ``POST /previews-readiness/dismiss`` were being wiped when the
        user hit Save in the server edit modal. Root cause:
        ``_validate_server_payload`` enumerates known fields explicitly
        and ``health_dismissals`` wasn't in the whitelist, so updating
        any field would silently drop it on the next ``servers[i] =
        updated``.

        Pin: dismissals set BEFORE the update must survive the update,
        even when the update body omits the field entirely (which is
        the normal path — the modal save UI never sends it).

        Bug-blindness guard: the assertion uses ``==`` against the
        exact list, not just ``"health_dismissals" in servers[0]`` —
        a regression that wrote ``[]`` would pass the membership check
        and miss the bug.
        """
        _seed_media_servers(
            [
                {
                    "id": "s1",
                    "type": "emby",
                    "name": "Emby",
                    "enabled": True,
                    "url": "http://emby",
                    "auth": {"api_key": "k"},
                    "health_dismissals": [
                        "library_settings:FSEventLibraryUpdatesEnabled",
                        "vendor_extraction:5",
                    ],
                }
            ]
        )
        # Simulate hitting Save with the form fields the modal owns —
        # health_dismissals is NOT in the body.
        response = client.put(
            "/api/servers/s1",
            headers=auth_headers,
            json={"name": "Emby Renamed"},
        )
        assert response.status_code == 200
        servers = get_settings_manager().get("media_servers")
        assert servers[0]["name"] == "Emby Renamed"
        assert servers[0]["health_dismissals"] == [
            "library_settings:FSEventLibraryUpdatesEnabled",
            "vendor_extraction:5",
        ], (
            "Saving the server form must NOT wipe health_dismissals — "
            "that field is managed by a separate endpoint and the form "
            "never sends it. Without the carry-forward in "
            "_validate_server_payload, dismiss → save is a footgun."
        )

    def test_save_with_explicit_health_dismissals_in_body_writes_through(self, client, auth_headers):
        """Companion to the preservation test above: when the body DOES
        carry ``health_dismissals``, it wins (overrides the existing
        value). This pins normal CRUD semantics for the field — a
        future client that wants to bulk-edit dismissals via the
        server PUT route can.
        """
        _seed_media_servers(
            [
                {
                    "id": "s1",
                    "type": "emby",
                    "name": "Emby",
                    "enabled": True,
                    "url": "http://emby",
                    "auth": {"api_key": "k"},
                    "health_dismissals": ["old:row"],
                }
            ]
        )
        response = client.put(
            "/api/servers/s1",
            headers=auth_headers,
            json={"name": "Emby Renamed", "health_dismissals": ["new:row"]},
        )
        assert response.status_code == 200
        servers = get_settings_manager().get("media_servers")
        assert servers[0]["health_dismissals"] == ["new:row"], (
            "Explicit health_dismissals in body must override the existing value, not merge with it."
        )


class TestDeleteServer:
    def test_removes_server(self, client, auth_headers):
        _seed_media_servers(
            [
                {
                    "id": "s1",
                    "type": "emby",
                    "name": "Emby",
                    "enabled": True,
                    "url": "http://emby",
                    "auth": {},
                },
                {
                    "id": "s2",
                    "type": "jellyfin",
                    "name": "Jellyfin",
                    "enabled": True,
                    "url": "http://jellyfin",
                    "auth": {},
                },
            ]
        )
        response = client.delete("/api/servers/s1", headers=auth_headers)
        assert response.status_code == 200
        assert response.get_json()["deleted"] == "s1"
        servers = get_settings_manager().get("media_servers")
        assert {s["id"] for s in servers} == {"s2"}

    def test_404_when_unknown(self, client, auth_headers):
        response = client.delete("/api/servers/nope", headers=auth_headers)
        assert response.status_code == 404


class TestTestConnection:
    def test_emby_test_connection_succeeds(self, client, auth_headers, monkeypatch):
        from media_preview_generator.servers import ConnectionResult
        from media_preview_generator.servers.emby import EmbyServer

        def fake_test(self):
            return ConnectionResult(
                ok=True,
                server_id="abc",
                server_name="Test Emby",
                version="4.9",
                message="OK",
            )

        monkeypatch.setattr(EmbyServer, "test_connection", fake_test)
        response = client.post(
            "/api/servers/test-connection",
            headers=auth_headers,
            json={
                "type": "emby",
                "name": "Test",
                "url": "http://emby:8096",
                "auth": {"method": "api_key", "api_key": "k"},
            },
        )
        assert response.status_code == 200
        body = response.get_json()
        assert body["ok"] is True
        assert body["server_id"] == "abc"
        assert body["server_name"] == "Test Emby"

    def test_jellyfin_test_connection_failure_reported(self, client, auth_headers, monkeypatch):
        from media_preview_generator.servers import ConnectionResult
        from media_preview_generator.servers.jellyfin import JellyfinServer

        def fake_test(self):
            return ConnectionResult(ok=False, message="connection refused")

        monkeypatch.setattr(JellyfinServer, "test_connection", fake_test)
        response = client.post(
            "/api/servers/test-connection",
            headers=auth_headers,
            json={
                "type": "jellyfin",
                "name": "JF",
                "url": "http://jellyfin:8096",
                "auth": {"method": "api_key", "api_key": "k"},
            },
        )
        assert response.status_code == 200
        body = response.get_json()
        assert body["ok"] is False
        assert "refused" in body["message"]

    def test_test_connection_does_not_persist(self, client, auth_headers, monkeypatch):
        from media_preview_generator.servers import ConnectionResult
        from media_preview_generator.servers.emby import EmbyServer

        monkeypatch.setattr(
            EmbyServer,
            "test_connection",
            lambda self: ConnectionResult(ok=True, message="OK"),
        )
        response = client.post(
            "/api/servers/test-connection",
            headers=auth_headers,
            json={
                "type": "emby",
                "name": "Test",
                "url": "http://emby:8096",
                "auth": {"method": "api_key", "api_key": "k"},
            },
        )
        assert response.status_code == 200
        # Nothing persisted.
        assert get_settings_manager().get("media_servers") in (None, [])

    def test_invalid_payload_returns_400(self, client, auth_headers):
        response = client.post(
            "/api/servers/test-connection",
            headers=auth_headers,
            json={"type": "emby"},  # no name / url
        )
        assert response.status_code == 400
        assert response.get_json()["ok"] is False

    def test_url_without_scheme_is_rejected_with_friendly_error(self, client, auth_headers):
        """Issue #247 follow-up: typing a bare hostname like ``EmbyTest4``
        into the Add-Server URL field used to bubble up the raw
        ``requests`` error ``"Invalid URL 'EmbyTest4/System/Info': No
        scheme supplied"`` because ``_validate_server_payload`` only
        checked that ``url`` was non-empty.

        Plex's legacy ``/api/plex/test-connection`` already rejected this
        with a friendly hint (see ``api_plex.py``); the generic vendor-
        agnostic ``/api/servers/test-connection`` did not, so Emby +
        Jellyfin users got the raw exception. Pinning the hint and 400
        so future refactors can't silently drop the validation.

        Bug-blindness guard: asserts the response message names BOTH
        the bad URL and the example scheme, not just ``response.status_code
        == 400`` — a regression that returned 400 for a different reason
        (e.g. missing name) would pass a status-only check.
        """
        for vendor, bad_url in (("emby", "EmbyTest4"), ("jellyfin", "jf-host:8096"), ("plex", "plex.local")):
            response = client.post(
                "/api/servers/test-connection",
                headers=auth_headers,
                json={
                    "type": vendor,
                    "name": "T",
                    "url": bad_url,
                    "auth": {"method": "api_key", "api_key": "k"},
                },
            )
            assert response.status_code == 400, f"{vendor}: expected 400, got {response.status_code}"
            body = response.get_json()
            assert body["ok"] is False
            assert bad_url in body["message"], f"{vendor}: message should quote the bad URL, got {body['message']!r}"
            assert "http://" in body["message"], (
                f"{vendor}: message should show the scheme example, got {body['message']!r}"
            )


class TestOutputStatus:
    def _seed_emby(self, *, libraries=None):
        _seed_media_servers(
            [
                {
                    "id": "emby-1",
                    "type": "emby",
                    "name": "Emby",
                    "enabled": True,
                    "url": "http://emby:8096",
                    "auth": {"method": "api_key", "api_key": "k"},
                    "libraries": libraries or [],
                    "output": {"adapter": "emby_sidecar", "width": 320, "frame_interval": 10},
                }
            ]
        )

    def test_emby_reports_missing_when_sidecar_absent(self, client, auth_headers):
        self._seed_emby()
        response = client.get(
            "/api/servers/emby-1/output-status",
            headers=auth_headers,
            query_string={"path": "/tmp/nonexistent/Foo.mkv"},
        )
        assert response.status_code == 200
        data = response.get_json()
        assert data["server_type"] == "emby"
        assert data["adapter"] == "emby_sidecar"
        assert data["exists"] is False
        # The expected sidecar path is reported even though the file is missing.
        assert any(p.endswith("Foo-320-10.bif") for p in data["paths"])
        assert any(p.endswith("Foo-320-10.bif") for p in data["missing_paths"])

    def test_emby_reports_exists_when_sidecar_present(self, client, auth_headers, tmp_path):
        media_dir = tmp_path / "Movies"
        media_dir.mkdir()
        media_file = media_dir / "Test.mkv"
        media_file.write_bytes(b"")
        # Pre-create the sidecar Emby would write.
        sidecar = media_dir / "Test-320-10.bif"
        sidecar.write_bytes(b"\x89BIF\x0d\x0a\x1a\x0a")

        self._seed_emby()
        response = client.get(
            "/api/servers/emby-1/output-status",
            headers=auth_headers,
            query_string={"path": str(media_file)},
        )
        data = response.get_json()
        assert data["exists"] is True
        assert data["missing_paths"] == []

    def test_plex_derives_output_without_item_id(self, client, auth_headers, tmp_path, monkeypatch):
        import requests

        from media_preview_generator.output.plex_bundle import PlexBundleAdapter
        from media_preview_generator.output.plex_hash import calculate_plex_hash

        media_file = tmp_path / "video.mkv"
        media_file.write_bytes(b"media contents")
        destination = tmp_path / "plex"
        requests_made = []

        def reject_request(*args, **kwargs):
            requests_made.append((args, kwargs))
            raise requests.ConnectionError("Plex offline")

        monkeypatch.setattr(requests.sessions.Session, "request", reject_request)
        _seed_media_servers(
            [
                {
                    "id": "plex-1",
                    "type": "plex",
                    "name": "Plex",
                    "enabled": True,
                    "url": "http://plex:32400",
                    "auth": {"token": "t"},
                    "output": {"adapter": "plex_bundle", "plex_config_folder": str(destination)},
                }
            ]
        )
        response = client.get(
            "/api/servers/plex-1/output-status",
            headers=auth_headers,
            query_string={"path": str(media_file)},
        )
        data = response.get_json()
        assert response.status_code == 200
        expected = str(PlexBundleAdapter.bundle_bif_path(str(destination), calculate_plex_hash(str(media_file))))
        assert data["paths"] == [expected]
        assert data["missing_paths"] == [expected]
        assert requests_made == []
        assert data["exists"] is False

    def test_jellyfin_reports_missing_sheets_dir(self, client, auth_headers, tmp_path):
        # Sheet directory exists but contains no .jpg tiles yet —
        # exists must report False (the layout's "fresh" signal is
        # the presence of at least one tile under the per-resolution
        # sub-dir, not the presence of the directory shell).
        media_dir = tmp_path / "Show" / "S01"
        media_dir.mkdir(parents=True)
        media_file = media_dir / "S01E01.mkv"
        media_file.write_bytes(b"")
        sheet_dir = media_dir / "S01E01.trickplay" / "320 - 10x10"
        sheet_dir.mkdir(parents=True)
        # NOTE: 0.jpg deliberately omitted.

        _seed_media_servers(
            [
                {
                    "id": "jelly-1",
                    "type": "jellyfin",
                    "name": "Jelly",
                    "enabled": True,
                    "url": "http://jellyfin:8096",
                    "auth": {"method": "api_key", "api_key": "k"},
                    "output": {"adapter": "jellyfin_trickplay", "width": 320, "frame_interval": 10},
                }
            ]
        )

        response = client.get(
            "/api/servers/jelly-1/output-status",
            headers=auth_headers,
            query_string={"path": str(media_file), "item_id": "x"},
        )
        data = response.get_json()
        assert data["server_type"] == "jellyfin"
        # Sheet dir exists but contains no .jpg tiles — overall NOT exists.
        assert data["exists"] is False
        assert any("S01E01.trickplay" in p for p in data["missing_paths"])

    def test_off_media_jellyfin_answers_with_the_trickplay_folder_it_reports(self, client, auth_headers, tmp_path):
        guid = "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d"
        config_folder = tmp_path / "jellyfin-config"
        sheet0 = config_folder / "cache" / "trickplay" / "a1" / guid / "320 - 10x10" / "0.jpg"
        sheet0.parent.mkdir(parents=True)
        sheet0.write_bytes(b"jpg")
        output = {"width": 320, "save_with_media": False, "jellyfin_config_folder": str(config_folder)}
        _seed_media_servers(
            [
                {
                    "id": "jelly-1",
                    "type": "jellyfin",
                    "name": "Jelly",
                    "enabled": True,
                    "url": "http://jellyfin:8096",
                    "auth": {"method": "api_key", "api_key": "k"},
                    "output": output,
                }
            ]
        )

        with patch.object(
            JellyfinServer, "offmedia_trickplay_root", new_callable=PropertyMock, return_value="cache/trickplay"
        ):
            response = client.get(
                "/api/servers/jelly-1/output-status",
                headers=auth_headers,
                query_string={"path": str(tmp_path / "Foo.mkv"), "item_id": guid},
            )

        data = response.get_json()
        assert data["paths"] == [str(sheet0)]
        assert data["exists"] is True

    def test_404_when_server_missing(self, client, auth_headers):
        _seed_media_servers([])
        response = client.get(
            "/api/servers/missing/output-status",
            headers=auth_headers,
            query_string={"path": "/x"},
        )
        assert response.status_code == 404

    def test_400_when_path_missing(self, client, auth_headers):
        self._seed_emby()
        response = client.get(
            "/api/servers/emby-1/output-status",
            headers=auth_headers,
        )
        assert response.status_code == 400


class TestUninstallPlugin:
    """POST /uninstall-plugin — mirrors /install-plugin for the reverse flow."""

    def _seed_jelly(self):
        _seed_media_servers(
            [
                {
                    "id": "jelly-1",
                    "type": "jellyfin",
                    "name": "Jelly",
                    "enabled": True,
                    "url": "http://jellyfin:8096",
                    "auth": {"method": "api_key", "api_key": "k"},
                }
            ]
        )

    def test_non_jellyfin_rejected(self, client, auth_headers):
        """Uninstall only works on Jellyfin. Plex/Emby must 400."""
        _seed_media_servers(
            [
                {
                    "id": "emby-1",
                    "type": "emby",
                    "name": "Emby",
                    "enabled": True,
                    "url": "http://emby:8096",
                    "auth": {"method": "api_key", "api_key": "k"},
                }
            ]
        )
        response = client.post(
            "/api/servers/emby-1/uninstall-plugin",
            headers=auth_headers,
        )
        assert response.status_code == 400
        body = response.get_json()
        assert body["ok"] is False
        assert "jellyfin" in body["error"].lower()

    def test_server_not_found_returns_404(self, client, auth_headers):
        response = client.post(
            "/api/servers/missing/uninstall-plugin",
            headers=auth_headers,
        )
        assert response.status_code == 404

    def test_forwards_result_to_caller(self, client, auth_headers, monkeypatch):
        """The route must return what uninstall_plugin returned verbatim
        so the UI's step-list progress component works."""
        from media_preview_generator.servers.jellyfin import JellyfinServer

        self._seed_jelly()
        monkeypatch.setattr(
            JellyfinServer,
            "uninstall_plugin",
            lambda self: {
                "ok": True,
                "steps": [
                    {"step": "uninstall_package", "ok": True, "detail": "removed"},
                    {"step": "restart", "ok": True, "detail": "restart requested"},
                ],
                "error": "",
            },
        )
        response = client.post(
            "/api/servers/jelly-1/uninstall-plugin",
            headers=auth_headers,
        )
        assert response.status_code == 200
        body = response.get_json()
        assert body["ok"] is True
        assert len(body["steps"]) == 2
        assert body["steps"][0]["step"] == "uninstall_package"


class TestHealthCheckApplySetSchema:
    """/health-check/apply accepts both legacy 'flags' and new 'set' body shapes."""

    def _seed_jelly(self):
        _seed_media_servers(
            [
                {
                    "id": "jelly-1",
                    "type": "jellyfin",
                    "name": "Jelly",
                    "enabled": True,
                    "url": "http://jellyfin:8096",
                    "auth": {"method": "api_key", "api_key": "k"},
                }
            ]
        )

    def test_set_schema_forwards_explicit_values(self, client, auth_headers, monkeypatch):
        """The 'set' body must delegate to apply_flag_values with the
        parsed targets VERBATIM — asserting kwargs, not just call count,
        so a future bug that strips/rewrites targets would break the test.

        Per .claude/rules/testing.md: "if removing a parameter from the
        SUT wouldn't break the test, the test isn't covering that
        parameter." This test asserts the exact targets list."""
        from media_preview_generator.servers.jellyfin import JellyfinServer

        self._seed_jelly()
        captured = {}

        def fake_apply_flag_values(self, targets):
            captured["targets"] = targets
            return {"m:EnableRealtimeMonitor": "ok"}

        monkeypatch.setattr(JellyfinServer, "apply_flag_values", fake_apply_flag_values)
        # Silence the plugin-cache warm probe.
        monkeypatch.setattr(JellyfinServer, "check_plugin_installed", lambda self: {"installed": True})

        response = client.post(
            "/api/servers/jelly-1/health-check/apply",
            headers=auth_headers,
            json={"set": [{"flag": "EnableRealtimeMonitor", "value": False, "library_ids": ["m"]}]},
        )
        assert response.status_code == 200
        assert response.get_json()["ok"] is True

        # The SUT's contract: targets forwarded unchanged.
        assert captured["targets"] == [{"flag": "EnableRealtimeMonitor", "value": False, "library_ids": ["m"]}]

    def test_destructive_disable_without_phrase_is_rejected_400(self, client, auth_headers, monkeypatch):
        """CRITICAL guardrail: EnableTrickplayImageExtraction=false deletes
        published .trickplay/ tiles on Jellyfin's next refresh. The UI
        modal requires typing 'disable trickplay' before POSTing — but
        the UI is UX gloss. A curl/bookmarklet/XHR replay that skips
        the modal MUST still carry the phrase or the route 400s.

        This test asserts: POSTing the destructive (flag, value) WITHOUT
        a confirm key gets rejected and apply_flag_values is NOT called.
        Removing the server-side guardrail would let this test pass
        ONLY if we forget to patch apply_flag_values — so we patch it
        with a side_effect=AssertionError to prove the route blocks
        BEFORE the adapter ever sees the request."""
        from media_preview_generator.servers.jellyfin import JellyfinServer

        self._seed_jelly()

        def _should_not_be_called(self, targets):
            raise AssertionError("apply_flag_values was called — destructive guardrail regressed")

        monkeypatch.setattr(JellyfinServer, "apply_flag_values", _should_not_be_called)
        monkeypatch.setattr(JellyfinServer, "check_plugin_installed", lambda self: {"installed": True})

        response = client.post(
            "/api/servers/jelly-1/health-check/apply",
            headers=auth_headers,
            json={
                "set": [{"flag": "EnableTrickplayImageExtraction", "value": False, "library_ids": ["m"]}],
                # NO confirm key — must 400.
            },
        )
        assert response.status_code == 400, response.get_json()
        body = response.get_json()
        assert "destructive" in body["error"].lower() or "typed confirmation" in body["error"].lower()

    def test_destructive_disable_with_wrong_phrase_is_rejected(self, client, auth_headers, monkeypatch):
        """Wrong phrase in confirm must also 400 — full parity with the
        UI's type-to-confirm: 'disable' ≠ 'disable trickplay'."""
        from media_preview_generator.servers.jellyfin import JellyfinServer

        self._seed_jelly()
        monkeypatch.setattr(
            JellyfinServer,
            "apply_flag_values",
            lambda self, targets: (_ for _ in ()).throw(AssertionError("should not be called")),
        )
        monkeypatch.setattr(JellyfinServer, "check_plugin_installed", lambda self: {"installed": True})

        response = client.post(
            "/api/servers/jelly-1/health-check/apply",
            headers=auth_headers,
            json={
                "set": [{"flag": "EnableTrickplayImageExtraction", "value": False, "library_ids": ["m"]}],
                "confirm": {"EnableTrickplayImageExtraction": "wrong phrase"},
            },
        )
        assert response.status_code == 400

    def test_destructive_disable_with_correct_phrase_proceeds(self, client, auth_headers, monkeypatch):
        """When the phrase matches exactly, the request proceeds to
        apply_flag_values and returns 200. This is the happy path —
        ensures the guardrail hasn't become a blanket reject."""
        from media_preview_generator.servers.jellyfin import JellyfinServer

        self._seed_jelly()
        captured = {}

        def fake_apply(self, targets):
            captured["targets"] = targets
            return {"m:EnableTrickplayImageExtraction": "ok"}

        monkeypatch.setattr(JellyfinServer, "apply_flag_values", fake_apply)
        monkeypatch.setattr(JellyfinServer, "check_plugin_installed", lambda self: {"installed": True})

        response = client.post(
            "/api/servers/jelly-1/health-check/apply",
            headers=auth_headers,
            json={
                "set": [{"flag": "EnableTrickplayImageExtraction", "value": False, "library_ids": ["m"]}],
                "confirm": {"EnableTrickplayImageExtraction": "disable trickplay"},
            },
        )
        assert response.status_code == 200
        assert response.get_json()["ok"] is True
        assert captured["targets"] == [{"flag": "EnableTrickplayImageExtraction", "value": False, "library_ids": ["m"]}]

    def test_set_schema_validates_each_row(self, client, auth_headers):
        """Malformed 'set' rows must 400 — empty flag, missing value, bad library_ids."""
        self._seed_jelly()

        # Empty flag.
        resp = client.post(
            "/api/servers/jelly-1/health-check/apply",
            headers=auth_headers,
            json={"set": [{"flag": "", "value": True}]},
        )
        assert resp.status_code == 400

        # Missing value key.
        resp = client.post(
            "/api/servers/jelly-1/health-check/apply",
            headers=auth_headers,
            json={"set": [{"flag": "X"}]},
        )
        assert resp.status_code == 400

        # Bad library_ids type.
        resp = client.post(
            "/api/servers/jelly-1/health-check/apply",
            headers=auth_headers,
            json={"set": [{"flag": "EnableRealtimeMonitor", "value": True, "library_ids": "not-a-list"}]},
        )
        assert resp.status_code == 400
        assert "library_ids" in resp.get_json()["error"]

    @pytest.mark.parametrize("value", ["false", 0, None], ids=["string", "zero", "null"])
    def test_a_value_that_is_not_a_boolean_is_refused(self, client, auth_headers, value):
        """Anything falsy but not False would slip past the typed confirmation and still be written as off."""
        self._seed_jelly()

        resp = client.post(
            "/api/servers/jelly-1/health-check/apply",
            headers=auth_headers,
            json={"set": [{"flag": "EnableTrickplayImageExtraction", "value": value}]},
        )

        assert resp.status_code == 400
        assert resp.get_json()["error"] == "set[0].value must be true or false"

    @pytest.mark.parametrize("server_type", ["plex", "emby", "jellyfin"])
    def test_a_setting_the_server_type_does_not_offer_is_refused(self, client, auth_headers, server_type):
        _seed_media_servers(
            [
                {
                    "id": "s-1",
                    "type": server_type,
                    "name": "S",
                    "enabled": True,
                    "url": "http://server:8096",
                    "auth": {"method": "api_key", "api_key": "k", "token": "t"},
                }
            ]
        )

        resp = client.post(
            "/api/servers/s-1/health-check/apply",
            headers=auth_headers,
            json={"set": [{"flag": "PreferredMetadataLanguage", "value": True}]},
        )

        assert resp.status_code == 400
        assert "doesn't change the setting" in resp.get_json()["error"]

    def test_legacy_flags_schema_still_works(self, client, auth_headers, monkeypatch):
        """Existing callers that post {'flags': [...]} MUST keep working —
        'flags' delegates to apply_recommended_settings, not apply_flag_values."""
        from media_preview_generator.servers.jellyfin import JellyfinServer

        self._seed_jelly()
        captured = {}

        def fake_apply_recommended(self, flags=None):
            captured["flags"] = flags
            return {"m:EnableRealtimeMonitor": "ok"}

        def fake_apply_flag_values(self, targets):
            raise AssertionError("legacy 'flags' schema must NOT dispatch to apply_flag_values")

        monkeypatch.setattr(JellyfinServer, "apply_recommended_settings", fake_apply_recommended)
        monkeypatch.setattr(JellyfinServer, "apply_flag_values", fake_apply_flag_values)
        monkeypatch.setattr(JellyfinServer, "check_plugin_installed", lambda self: {"installed": True})

        response = client.post(
            "/api/servers/jelly-1/health-check/apply",
            headers=auth_headers,
            json={"flags": ["EnableRealtimeMonitor"]},
        )
        assert response.status_code == 200
        assert captured["flags"] == ["EnableRealtimeMonitor"]

    def test_empty_body_still_fixes_everything(self, client, auth_headers, monkeypatch):
        """Legacy 'fix all' — empty body delegates to apply_recommended_settings(flags=None)."""
        from media_preview_generator.servers.jellyfin import JellyfinServer

        self._seed_jelly()
        captured = {}

        def fake_apply_recommended(self, flags=None):
            captured["flags"] = flags
            return {}

        monkeypatch.setattr(JellyfinServer, "apply_recommended_settings", fake_apply_recommended)
        monkeypatch.setattr(JellyfinServer, "check_plugin_installed", lambda self: {"installed": True})

        response = client.post(
            "/api/servers/jelly-1/health-check/apply",
            headers=auth_headers,
            json={},
        )
        assert response.status_code == 200
        # apply_recommended_settings got flags=None (fix every issue).
        assert captured["flags"] is None


class TestPreviewsReadinessRoute:
    """Unified /previews-readiness must delegate to live.previews_readiness()
    for every vendor and return the envelope as-is."""

    @pytest.mark.parametrize(
        ("vendor_type", "server_cls_path"),
        [
            ("plex", "media_preview_generator.servers.plex.PlexServer"),
            ("emby", "media_preview_generator.servers.emby.EmbyServer"),
            ("jellyfin", "media_preview_generator.servers.jellyfin.JellyfinServer"),
        ],
    )
    def test_shape_matches_across_vendors(self, client, auth_headers, monkeypatch, vendor_type, server_cls_path):
        """Matrix test (per .claude/rules/testing.md):
        every vendor's readiness payload flows through the route unchanged.
        A regression where /previews-readiness silently dropped 'sections'
        or repackaged the envelope would get caught here."""
        import importlib

        module_name, cls_name = server_cls_path.rsplit(".", 1)
        cls = getattr(importlib.import_module(module_name), cls_name)

        auth = {"token": "t"} if vendor_type == "plex" else {"method": "api_key", "api_key": "k"}
        _seed_media_servers(
            [
                {
                    "id": f"{vendor_type}-1",
                    "type": vendor_type,
                    "name": vendor_type.capitalize(),
                    "enabled": True,
                    "url": f"http://{vendor_type}:8096",
                    "auth": auth,
                    "output": {"plex_config_folder": "/cfg"} if vendor_type == "plex" else {},
                }
            ]
        )

        expected = {
            "vendor": vendor_type,
            "overall_ok": True,
            "sections": [
                {
                    "id": "connection",
                    "title": "Connection",
                    "ok": True,
                    "severity": "critical",
                    "checks": [],
                }
            ],
        }
        monkeypatch.setattr(cls, "previews_readiness", lambda self: expected)
        # Silence any vendor-specific cache-warm probes.
        if hasattr(cls, "check_plugin_installed"):
            monkeypatch.setattr(cls, "check_plugin_installed", lambda self: {"installed": False})

        response = client.get(
            f"/api/servers/{vendor_type}-1/previews-readiness",
            headers=auth_headers,
        )
        assert response.status_code == 200, response.get_json()
        body = response.get_json()
        # Route forwards the vendor envelope verbatim.
        assert body == expected

    def test_jellyfin_previews_readiness_self_warms_plugin_cache(self):
        """Contract test: JellyfinServer.previews_readiness() MUST probe
        check_plugin_installed() as its FIRST step so fresh instances
        see the correct plugin state before downstream checks
        (library recommendations) read the cache.

        The route deliberately does NOT warm the cache itself — it
        relies on this self-warm. If this property regresses (e.g.
        someone moves the plugin probe later, or drops it), fresh
        instances default to plugin-absent recommendations. Same bug
        class as the wrong-pin dispatcher bug.

        Verifies at the adapter level (not the route) so the check is
        location-independent: any caller of previews_readiness gets
        the warm for free."""
        from unittest.mock import MagicMock

        from media_preview_generator.servers import ServerConfig, ServerType
        from media_preview_generator.servers.jellyfin import JellyfinServer

        cfg = ServerConfig(
            id="j",
            type=ServerType.JELLYFIN,
            name="J",
            enabled=True,
            url="http://jf:8096",
            auth={"method": "api_key", "api_key": "k"},
        )
        jelly = JellyfinServer(cfg)

        call_order: list[str] = []

        def fake_check_plugin():
            call_order.append("check_plugin_installed")
            return {"installed": True, "version": "10.11.0.2", "error": ""}

        def fake_request(method, url, **kwargs):
            call_order.append(f"{method} {url}")
            if url == "/System/Info":
                return MagicMock(
                    status_code=200, json=MagicMock(return_value={"Version": "10.11.8"}), raise_for_status=MagicMock()
                )
            if url == "/System/Configuration":
                return MagicMock(
                    status_code=200,
                    json=MagicMock(
                        return_value={
                            "TrickplayOptions": {
                                "TileWidth": 10,
                                "TileHeight": 10,
                                "Interval": 10000,
                                "WidthResolutions": [320],
                            }
                        }
                    ),
                    raise_for_status=MagicMock(),
                )
            if url == "/Library/VirtualFolders":
                return MagicMock(status_code=200, json=MagicMock(return_value=[]), raise_for_status=MagicMock())
            raise AssertionError(f"unexpected {method} {url}")

        import unittest.mock

        with (
            unittest.mock.patch.object(jelly, "check_plugin_installed", side_effect=fake_check_plugin),
            unittest.mock.patch.object(JellyfinServer, "_request", side_effect=fake_request),
        ):
            jelly.previews_readiness()

        # The self-warm MUST be the first thing that happens — before
        # any /System/Info, /System/Configuration, or
        # /Library/VirtualFolders probe. Removing it or reordering it
        # would break the cache-consistency property callers depend on.
        assert call_order[0] == "check_plugin_installed", (
            "previews_readiness() must call check_plugin_installed() FIRST to "
            "warm the per-instance cache — fresh instances depend on this or "
            "library recommendations default to plugin-absent (wrong in Mode A). "
            f"Got call order: {call_order[:5]}"
        )


class TestPreviewsReadinessDismissal:
    """Issue #237: per-check dismissal flow.

    Two endpoints (POST dismiss/undismiss) + the GET handler tagging
    dismissed checks. Storage: per-server ``health_dismissals`` list
    inside ``media_servers[*]``.
    """

    def _seed_plex(self, dismissals: list[str] | None = None) -> None:
        entry: dict = {
            "id": "plex-1",
            "type": "plex",
            "name": "Plex",
            "enabled": True,
            "url": "http://plex:32400",
            "auth": {"method": "token", "token": "t"},
        }
        if dismissals is not None:
            entry["health_dismissals"] = list(dismissals)
        _seed_media_servers([entry])

    def test_dismiss_adds_check_id_to_list(self, client, auth_headers):
        self._seed_plex()
        response = client.post(
            "/api/servers/plex-1/previews-readiness/dismiss",
            headers=auth_headers,
            json={"check_id": "library_settings:FSEventLibraryUpdatesEnabled"},
        )
        assert response.status_code == 200, response.get_json()
        body = response.get_json()
        assert body["ok"] is True
        assert body["health_dismissals"] == ["library_settings:FSEventLibraryUpdatesEnabled"]
        # Persisted to settings.json.
        sm = get_settings_manager()
        servers = sm.get("media_servers")
        assert servers[0]["health_dismissals"] == ["library_settings:FSEventLibraryUpdatesEnabled"]

    def test_dismiss_is_idempotent(self, client, auth_headers):
        """Re-dismissing an already-dismissed check is a 200 no-op (no
        duplicate entries). The frontend may double-click; the
        backend must not pile up duplicates."""
        self._seed_plex(dismissals=["library_settings:FSEventLibraryUpdatesEnabled"])
        response = client.post(
            "/api/servers/plex-1/previews-readiness/dismiss",
            headers=auth_headers,
            json={"check_id": "library_settings:FSEventLibraryUpdatesEnabled"},
        )
        assert response.status_code == 200
        body = response.get_json()
        assert body["health_dismissals"] == ["library_settings:FSEventLibraryUpdatesEnabled"]

    def test_undismiss_removes_check_id(self, client, auth_headers):
        self._seed_plex(
            dismissals=[
                "library_settings:FSEventLibraryUpdatesEnabled",
                "vendor_extraction:5",
            ]
        )
        response = client.post(
            "/api/servers/plex-1/previews-readiness/undismiss",
            headers=auth_headers,
            json={"check_id": "library_settings:FSEventLibraryUpdatesEnabled"},
        )
        assert response.status_code == 200
        body = response.get_json()
        assert body["health_dismissals"] == ["vendor_extraction:5"]

    def test_undismiss_of_absent_is_noop(self, client, auth_headers):
        """Undismissing a check that wasn't dismissed is a 200 no-op."""
        self._seed_plex(dismissals=["library_settings:FSEventLibraryUpdatesEnabled"])
        response = client.post(
            "/api/servers/plex-1/previews-readiness/undismiss",
            headers=auth_headers,
            json={"check_id": "never_dismissed"},
        )
        assert response.status_code == 200
        body = response.get_json()
        assert body["health_dismissals"] == ["library_settings:FSEventLibraryUpdatesEnabled"]

    def test_dismiss_missing_check_id_returns_400(self, client, auth_headers):
        self._seed_plex()
        response = client.post(
            "/api/servers/plex-1/previews-readiness/dismiss",
            headers=auth_headers,
            json={},
        )
        assert response.status_code == 400
        assert response.get_json()["ok"] is False

    def test_dismiss_unknown_server_returns_404(self, client, auth_headers):
        self._seed_plex()
        response = client.post(
            "/api/servers/nope/previews-readiness/dismiss",
            headers=auth_headers,
            json={"check_id": "anything"},
        )
        assert response.status_code == 404

    def test_get_handler_tags_dismissed_checks(self, client, auth_headers, monkeypatch):
        """GET /previews-readiness must mark checks in the server's
        health_dismissals list with ``dismissed: true``. Raw audit
        state (ok, severity) is preserved — bucketing happens on the
        frontend.

        Matrix coverage: one dismissed check, one not dismissed,
        same response. Asserts the tag is applied to the right row
        and NOT to others.
        """
        from media_preview_generator.servers.plex import PlexServer

        self._seed_plex(dismissals=["library_settings:FSEventLibraryUpdatesEnabled"])
        payload = {
            "vendor": "plex",
            "overall_ok": True,
            "sections": [
                {
                    "id": "library_settings",
                    "title": "Library settings",
                    "ok": False,
                    "severity": "recommended",
                    "checks": [
                        {
                            "id": "library_settings:FSEventLibraryUpdatesEnabled",
                            "label": "Scan my library automatically",
                            "ok": False,
                            "severity": "recommended",
                        },
                        {
                            "id": "library_settings:FSEventLibraryPartialScanEnabled",
                            "label": "Run a partial scan when changes are detected",
                            "ok": False,
                            "severity": "recommended",
                        },
                    ],
                },
            ],
        }
        monkeypatch.setattr(PlexServer, "previews_readiness", lambda self: payload)

        response = client.get(
            "/api/servers/plex-1/previews-readiness",
            headers=auth_headers,
        )
        assert response.status_code == 200
        body = response.get_json()
        checks = body["sections"][0]["checks"]
        # Dismissed check is tagged.
        dismissed_check = next(c for c in checks if c["id"] == "library_settings:FSEventLibraryUpdatesEnabled")
        assert dismissed_check.get("dismissed") is True
        # Raw audit state preserved — dismissal doesn't mutate ok/severity.
        assert dismissed_check["ok"] is False
        assert dismissed_check["severity"] == "recommended"
        # Other check is NOT tagged.
        other_check = next(c for c in checks if c["id"] == "library_settings:FSEventLibraryPartialScanEnabled")
        assert "dismissed" not in other_check or other_check["dismissed"] is False

    def test_get_handler_no_dismissals_returns_payload_unchanged(self, client, auth_headers, monkeypatch):
        """When health_dismissals is absent/empty, the GET handler
        must NOT add ``dismissed: false`` markers everywhere — the
        payload should pass through verbatim. This keeps frontend
        compatibility with older payloads / unaware vendors."""
        from media_preview_generator.servers.plex import PlexServer

        self._seed_plex()  # no health_dismissals field at all
        payload = {
            "vendor": "plex",
            "overall_ok": True,
            "sections": [
                {
                    "id": "library_settings",
                    "title": "Library settings",
                    "ok": True,
                    "severity": "info",
                    "checks": [{"id": "x", "label": "X", "ok": True, "severity": "info"}],
                },
            ],
        }
        monkeypatch.setattr(PlexServer, "previews_readiness", lambda self: payload)

        response = client.get(
            "/api/servers/plex-1/previews-readiness",
            headers=auth_headers,
        )
        assert response.status_code == 200
        check = response.get_json()["sections"][0]["checks"][0]
        assert "dismissed" not in check


class TestDisabledServerGates:
    """Disabled servers must never be probed by ANY endpoint.

    The user disables a server to pause it. Every probe-style endpoint
    (test-connection, previews-readiness, health-check + apply, refresh-
    libraries, install/uninstall-plugin, trickplay-fix-all,
    vendor-extraction + status, scheduled-trickplay) must short-circuit
    *before* instantiating a live client — otherwise a stale tab, a
    bookmarked URL, or a third-party automation can wake a paused
    server.

    Bug-blind guard: each test asserts that ``_instantiate_for_probe``
    is NEVER called, not just that the response shape looks right. A
    future change that removes the gate but happens to return the same
    JSON shape would still fail these tests.
    """

    @staticmethod
    def _seed_disabled_plex():
        _seed_media_servers(
            [
                {
                    "id": "plex-paused",
                    "type": "plex",
                    "name": "Paused Plex",
                    "enabled": False,
                    "url": "http://plex:32400",
                    "auth": {"method": "token", "token": "tok"},
                    "libraries": [],
                }
            ]
        )

    @staticmethod
    def _seed_disabled_jellyfin():
        _seed_media_servers(
            [
                {
                    "id": "jf-paused",
                    "type": "jellyfin",
                    "name": "Paused JF",
                    "enabled": False,
                    "url": "http://jellyfin:8096",
                    "auth": {"method": "api_key", "api_key": "k"},
                    "libraries": [],
                }
            ]
        )

    @pytest.fixture
    def probe_spy(self, monkeypatch):
        """Replace _instantiate_for_probe with a recording spy.

        Any call to the spy is a regression — the disabled gate must
        run before any live client is built. Tests assert ``spy.calls``
        stays empty.
        """

        class Spy:
            def __init__(self):
                self.calls = []

            def __call__(self, cfg):
                self.calls.append(cfg)
                raise AssertionError(
                    "_instantiate_for_probe was called for a disabled server — "
                    "the disabled-gate short-circuit is missing on this route."
                )

        spy = Spy()
        monkeypatch.setattr(
            "media_preview_generator.web.routes.api_servers._instantiate_for_probe",
            spy,
        )
        return spy

    def _assert_disabled_envelope(self, response, *, expected_status: int = 409):
        assert response.status_code == expected_status
        body = response.get_json() or {}
        assert body.get("ok") is False
        assert body.get("disabled") is True
        # Both keys present so any frontend handler (some read ``error``,
        # some read ``message``) renders a clear message.
        assert "disabled" in (body.get("message") or "").lower()
        assert "disabled" in (body.get("error") or "").lower()

    def test_test_connection_short_circuits_when_disabled(self, client, auth_headers, probe_spy):
        self._seed_disabled_plex()
        response = client.post("/api/servers/plex-paused/test-connection", headers=auth_headers)
        self._assert_disabled_envelope(response)
        assert probe_spy.calls == []

    def test_previews_readiness_short_circuits_when_disabled(self, client, auth_headers, probe_spy):
        self._seed_disabled_plex()
        response = client.get("/api/servers/plex-paused/previews-readiness", headers=auth_headers)
        self._assert_disabled_envelope(response)
        # The envelope shape mirrors the readiness contract so a frontend
        # that bypasses its own pre-gate still renders cleanly.
        body = response.get_json()
        assert body.get("vendor") == "plex"
        assert body.get("sections") == []
        assert probe_spy.calls == []

    def test_health_check_short_circuits_when_disabled(self, client, auth_headers, probe_spy):
        self._seed_disabled_jellyfin()
        response = client.get("/api/servers/jf-paused/health-check", headers=auth_headers)
        self._assert_disabled_envelope(response)
        assert probe_spy.calls == []

    def test_health_check_apply_short_circuits_when_disabled(self, client, auth_headers, probe_spy):
        self._seed_disabled_jellyfin()
        response = client.post(
            "/api/servers/jf-paused/health-check/apply",
            headers=auth_headers,
            json={},
        )
        self._assert_disabled_envelope(response)
        assert probe_spy.calls == []

    def test_refresh_libraries_short_circuits_when_disabled(self, client, auth_headers, probe_spy):
        self._seed_disabled_plex()
        response = client.post("/api/servers/plex-paused/refresh-libraries", headers=auth_headers)
        self._assert_disabled_envelope(response)
        assert probe_spy.calls == []

    def test_install_plugin_short_circuits_when_disabled(self, client, auth_headers, probe_spy):
        self._seed_disabled_jellyfin()
        response = client.post("/api/servers/jf-paused/install-plugin", headers=auth_headers)
        self._assert_disabled_envelope(response)
        assert probe_spy.calls == []

    def test_uninstall_plugin_short_circuits_when_disabled(self, client, auth_headers, probe_spy):
        self._seed_disabled_jellyfin()
        response = client.post("/api/servers/jf-paused/uninstall-plugin", headers=auth_headers)
        self._assert_disabled_envelope(response)
        assert probe_spy.calls == []

    def test_trickplay_options_short_circuits_when_disabled(self, client, auth_headers, probe_spy):
        self._seed_disabled_jellyfin()
        response = client.post("/api/servers/jf-paused/trickplay-options", headers=auth_headers, json={})
        self._assert_disabled_envelope(response)
        assert probe_spy.calls == []

    def test_trickplay_fix_all_short_circuits_when_disabled(self, client, auth_headers, probe_spy):
        self._seed_disabled_jellyfin()
        response = client.post(
            "/api/servers/jf-paused/trickplay-fix-all",
            headers=auth_headers,
        )
        self._assert_disabled_envelope(response)
        assert probe_spy.calls == []

    def test_vendor_extraction_short_circuits_when_disabled(self, client, auth_headers, probe_spy):
        self._seed_disabled_plex()
        response = client.post(
            "/api/servers/plex-paused/vendor-extraction",
            headers=auth_headers,
            json={"scan_extraction": False},
        )
        self._assert_disabled_envelope(response)
        assert probe_spy.calls == []

    def test_vendor_extraction_status_short_circuits_when_disabled(self, client, auth_headers, probe_spy):
        self._seed_disabled_plex()
        response = client.get(
            "/api/servers/plex-paused/vendor-extraction/status",
            headers=auth_headers,
        )
        self._assert_disabled_envelope(response)
        assert probe_spy.calls == []

    def test_scheduled_trickplay_short_circuits_when_disabled(self, client, auth_headers, probe_spy):
        self._seed_disabled_jellyfin()
        response = client.post(
            "/api/servers/jf-paused/scheduled-trickplay",
            headers=auth_headers,
            json={"enabled": False},
        )
        self._assert_disabled_envelope(response)
        assert probe_spy.calls == []

    def test_output_status_short_circuits_when_disabled(self, client, auth_headers, monkeypatch):
        """Disabled output-status must stop before resolving paths or building clients."""
        self._seed_disabled_plex()

        from unittest.mock import MagicMock

        adapter_for_server = MagicMock()
        monkeypatch.setattr("media_preview_generator.output.adapter_for_server", adapter_for_server)

        response = client.get(
            "/api/servers/plex-paused/output-status",
            headers=auth_headers,
            query_string={"path": "/data/movies/Foo.mkv", "item_id": "12345"},
        )
        self._assert_disabled_envelope(response)
        adapter_for_server.assert_not_called()

    def test_enabled_server_still_probes(self, client, auth_headers, monkeypatch):
        """Sanity-check the opposite cell: enabled servers DO get probed.

        Without this, a regression that gates regardless of state would
        pass every test above. Asserts ``_instantiate_for_probe`` IS
        called when the server is enabled.
        """
        _seed_media_servers(
            [
                {
                    "id": "plex-on",
                    "type": "plex",
                    "name": "Live Plex",
                    "enabled": True,
                    "url": "http://plex:32400",
                    "auth": {"method": "token", "token": "tok"},
                    "libraries": [],
                }
            ]
        )

        calls: list = []
        from media_preview_generator.servers import ConnectionResult
        from media_preview_generator.servers.plex import PlexServer

        def fake_test(self):
            calls.append("probed")
            return ConnectionResult(ok=True, server_id="x", server_name="X", version="1", message="OK")

        monkeypatch.setattr(PlexServer, "test_connection", fake_test)
        response = client.post("/api/servers/plex-on/test-connection", headers=auth_headers)
        assert response.status_code == 200
        assert response.get_json()["ok"] is True
        assert calls == ["probed"], "enabled server should be probed exactly once"

    def test_enabled_default_when_key_missing(self, client, auth_headers, monkeypatch):
        """A media_servers entry without an ``enabled`` key behaves as enabled.

        Back-compat: settings files saved before the toggle existed must
        still probe. The matrix here is the third cell (enabled=True,
        enabled=False, enabled-missing). Without this row, a regression
        that flipped the default to disabled would silently pass — the
        "tested two of three branches" gap the project guide
        calls out.
        """
        _seed_media_servers(
            [
                {
                    "id": "plex-legacy",
                    "type": "plex",
                    "name": "Legacy Plex",
                    # NOTE: no ``enabled`` key — pre-toggle settings shape
                    "url": "http://plex:32400",
                    "auth": {"method": "token", "token": "tok"},
                    "libraries": [],
                }
            ]
        )

        from media_preview_generator.servers import ConnectionResult
        from media_preview_generator.servers.plex import PlexServer

        monkeypatch.setattr(
            PlexServer,
            "test_connection",
            lambda self: ConnectionResult(ok=True, server_id="x", server_name="X", version="1", message="OK"),
        )
        response = client.post("/api/servers/plex-legacy/test-connection", headers=auth_headers)
        assert response.status_code == 200
        assert response.get_json()["ok"] is True

    def test_create_disabled_server_does_not_probe_identity(self, client, auth_headers, monkeypatch):
        """A user adding an initially-disabled server must not trigger an identity probe.

        ``_probe_for_identity`` runs during ``POST /api/servers`` to auto-
        discover the server's UUID for webhook matching. For a disabled
        entry it must short-circuit — same rule as every other probe
        path. The identity gets re-populated on the next save after the
        user re-enables the server.
        """
        calls: list = []
        from media_preview_generator.servers import ConnectionResult
        from media_preview_generator.servers.plex import PlexServer

        def fake_test(self):
            calls.append("probed")
            return ConnectionResult(ok=True, server_id="machine-abc", server_name="P", version="1", message="OK")

        monkeypatch.setattr(PlexServer, "test_connection", fake_test)

        response = client.post(
            "/api/servers",
            headers=auth_headers,
            json={
                "type": "plex",
                "name": "Pre-disabled",
                "enabled": False,
                "url": "http://plex:32400",
                "auth": {"method": "token", "token": "tok"},
                "libraries": [],
            },
        )
        # Create still succeeds (the entry is persisted); the identity
        # probe is what's gated, not the save itself.
        assert response.status_code == 201
        assert calls == [], "_probe_for_identity must not probe a disabled entry on create"
        # And no server_identity was recorded for the disabled entry.
        servers = get_settings_manager().get("media_servers") or []
        assert len(servers) == 1
        assert not servers[0].get("server_identity"), "disabled entry must not carry a probed identity"


class TestPreviewsReadinessMarkerRows:
    """The Intro & Credits rows reach the Setup Health card through the real route.

    These go through ``EmbyServer.previews_readiness`` itself rather than a stubbed envelope: the point is
    that the rows the vendor builds survive the route, including the dismissal tagging that keys on their ids.
    """

    MARKERS_ON = {"enabled": True, "library_ids": None, "emby": {"on_emby_redetect": "restore"}}

    def _seed_emby(self, markers: dict, dismissals: list[str] | None = None) -> None:
        entry: dict = {
            "id": "emby-1",
            "type": "emby",
            "name": "Emby",
            "enabled": True,
            "url": "http://emby:8096",
            "auth": {"method": "api_key", "api_key": "k"},
            "markers": markers,
        }
        if dismissals is not None:
            entry["health_dismissals"] = list(dismissals)
        _seed_media_servers([entry])

    def _probe(self, monkeypatch, capability: dict) -> None:
        """Stub every server call the Emby readiness probe makes, plus the Intro & Credits status."""
        from unittest.mock import MagicMock

        from media_preview_generator.servers.emby import EmbyServer

        def fake_request(self, method, url, **kwargs):
            if url == "/System/Info":
                return MagicMock(
                    status_code=200,
                    json=MagicMock(return_value={"Version": "4.10.0.40"}),
                    raise_for_status=MagicMock(),
                )
            if url == "/Library/VirtualFolders":
                return MagicMock(
                    status_code=200,
                    json=MagicMock(return_value=[]),
                    raise_for_status=MagicMock(),
                )
            if url == "/ScheduledTasks":
                return MagicMock(status_code=200, json=MagicMock(return_value=[]), raise_for_status=MagicMock())
            raise AssertionError(f"unexpected {method} {url}")

        def status_payload(live, config):
            return {
                "server_id": config.id,
                "server_type": "emby",
                "enabled": True,
                "settings": {},
                "capability": capability,
                "can_show": ["intro", "credits"],
                "libraries": [],
            }

        monkeypatch.setattr(EmbyServer, "_request", fake_request)
        monkeypatch.setattr(EmbyServer, "bridge_catalog_listed", lambda self: True)
        monkeypatch.setattr("media_preview_generator.markers.inspect.server_status_payload", status_payload)

    def test_route_returns_the_marker_rows_and_none_of_them_are_info(self, client, auth_headers, monkeypatch):
        """``servers.js _partitionChecks`` drops every ``info`` row — an info row here would never render."""
        self._seed_emby(self.MARKERS_ON)
        self._probe(
            monkeypatch,
            {"state": "plugin_outdated", "message": "", "details": {"plugin_version": "1.2.0"}, "warning": ""},
        )

        response = client.get("/api/servers/emby-1/previews-readiness", headers=auth_headers)

        assert response.status_code == 200, response.get_json()
        body = response.get_json()
        plugin = next(s for s in body["sections"] if s["id"] == "plugin")
        assert [c["id"] for c in plugin["checks"]] == ["markers_plugin_installed", "markers_plugin_outdated"]
        # The convention the install controls read: section id "plugin", first check's ``current``.
        assert plugin["checks"][0]["current"] == "1.2.0"
        marker_rows = [c for s in body["sections"] for c in s["checks"] if c["id"].startswith("markers_")]
        assert marker_rows
        assert all(c["severity"] in ("critical", "recommended") for c in marker_rows)

    def test_a_marker_row_can_be_dismissed_and_comes_back_tagged(self, client, auth_headers, monkeypatch):
        """The row ids are stable enough to be the dismissal key the shipped Dismiss link posts."""
        self._seed_emby(self.MARKERS_ON)
        self._probe(
            monkeypatch,
            {"state": "plugin_outdated", "message": "", "details": {"plugin_version": "1.2.0"}, "warning": ""},
        )

        dismissed = client.post(
            "/api/servers/emby-1/previews-readiness/dismiss",
            headers=auth_headers,
            json={"check_id": "markers_plugin_outdated"},
        )
        assert dismissed.status_code == 200, dismissed.get_json()

        body = client.get("/api/servers/emby-1/previews-readiness", headers=auth_headers).get_json()

        checks = {c["id"]: c for s in body["sections"] for c in s["checks"]}
        assert checks["markers_plugin_outdated"].get("dismissed") is True
        # Raw audit state is preserved — the frontend decides where the row lands.
        assert checks["markers_plugin_outdated"]["ok"] is False
        assert checks["markers_plugin_outdated"]["severity"] == "recommended"
        assert "dismissed" not in checks["markers_plugin_installed"]

    def test_feature_off_sends_one_row_and_no_plugin_section(self, client, auth_headers, monkeypatch):
        """Through the route: nothing about markers is claimed, and no probe is made for it."""
        self._seed_emby({"enabled": False, "library_ids": None, "emby": {"on_emby_redetect": "restore"}})
        from media_preview_generator.servers.emby import EmbyServer

        def never(live, config):
            raise AssertionError("a server with Intro & Credits off must not be probed for it")

        self._probe(monkeypatch, {"state": "ready", "message": "", "details": {}, "warning": ""})
        monkeypatch.setattr("media_preview_generator.markers.inspect.server_status_payload", never)
        monkeypatch.setattr(
            EmbyServer, "bridge_catalog_listed", lambda self: pytest.fail("catalogue read not expected")
        )

        body = client.get("/api/servers/emby-1/previews-readiness", headers=auth_headers).get_json()

        assert [s["id"] for s in body["sections"] if s["id"] == "plugin"] == []
        markers = next(s for s in body["sections"] if s["id"] == "markers")
        assert [c["id"] for c in markers["checks"]] == ["markers_off"]
        assert markers["checks"][0]["severity"] == "recommended"
        assert markers["checks"][0]["ok"] is True


class TestTrickplayOptionsRoute:
    """The tile-settings fix changes Jellyfin's server-wide tile settings and no library."""

    @staticmethod
    def _seed(server_type: str) -> None:
        _seed_media_servers(
            [
                {
                    "id": "s-1",
                    "type": server_type,
                    "name": "S",
                    "enabled": True,
                    "url": "http://server:8096",
                    "auth": {"method": "api_key", "api_key": "k", "token": "t"},
                }
            ]
        )

    def test_writes_the_server_configuration_and_no_library_options(self, client, auth_headers, monkeypatch):
        from unittest.mock import MagicMock

        from media_preview_generator.servers.jellyfin import JellyfinServer

        self._seed("jellyfin")
        calls: list[tuple[str, str]] = []

        def fake_request(self, method, path, **kwargs):
            calls.append((method, path))
            response = MagicMock(status_code=204)
            response.json.return_value = {"TrickplayOptions": {"TileWidth": 8}}
            return response

        monkeypatch.setattr(JellyfinServer, "_request", fake_request)

        response = client.post("/api/servers/s-1/trickplay-options", headers=auth_headers, json={})

        assert response.status_code == 200
        assert response.get_json()["ok"] is True
        assert calls == [("GET", "/System/Configuration"), ("POST", "/System/Configuration")]

    @pytest.mark.parametrize("server_type", ["plex", "emby"])
    def test_other_server_types_are_refused(self, client, auth_headers, server_type):
        self._seed(server_type)

        response = client.post("/api/servers/s-1/trickplay-options", headers=auth_headers, json={})

        assert response.status_code == 400
        assert response.get_json()["error"] == "trickplay-options is Jellyfin-only"
