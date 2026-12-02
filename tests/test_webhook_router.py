"""Tests for the universal webhook router (auto-detection + dispatch)."""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from media_preview_generator.web.settings_manager import get_settings_manager


@pytest.fixture
def mock_auth_config(tmp_path, monkeypatch):
    auth_file = str(tmp_path / "auth.json")
    monkeypatch.setattr("media_preview_generator.web.auth.AUTH_FILE", auth_file)
    from media_preview_generator.web.settings_manager import reset_settings_manager

    reset_settings_manager()
    from media_preview_generator.web.routes import clear_gpu_cache

    clear_gpu_cache()
    return str(tmp_path)


@pytest.fixture
def flask_app(tmp_path, mock_auth_config):
    from media_preview_generator.web.app import create_app

    app = create_app(config_dir=str(tmp_path))
    app.config["TESTING"] = True
    return app


@pytest.fixture
def client(flask_app):
    return flask_app.test_client()


@pytest.fixture
def webhook_token():
    """Configure a known webhook secret and return it.

    The existing webhooks_bp authenticator reads ``webhook_secret``
    (not ``webhook_token``) from settings — match that key name.
    """
    sm = get_settings_manager()
    sm.set("webhook_secret", "test-token")
    return "test-token"


@pytest.fixture
def auth_headers(webhook_token):
    return {"X-Auth-Token": webhook_token}


def _seed_servers(servers: list[dict]) -> None:
    sm = get_settings_manager()
    sm.set("media_servers", servers)


class TestSonarrWebhook:
    def test_path_payload_dispatched(self, client, auth_headers):
        _seed_servers(
            [
                {
                    "id": "emby-1",
                    "type": "emby",
                    "name": "Emby",
                    "enabled": True,
                    "url": "http://emby:8096",
                    "auth": {},
                    "libraries": [{"id": "1", "name": "TV", "remote_paths": ["/data/tv"], "enabled": True}],
                }
            ]
        )

        with patch(
            "media_preview_generator.web.webhook_router.create_vendor_webhook_job",
            return_value="job-fake-12345678",
        ) as proc:
            response = client.post(
                "/api/webhooks/incoming",
                headers={**auth_headers, "Content-Type": "application/json"},
                data=json.dumps(
                    {
                        "eventType": "Download",
                        "series": {"path": "/data/tv/Foo"},
                        "episodeFile": {"path": "/data/tv/Foo/S01E01.mkv"},
                    }
                ),
            )

        assert response.status_code == 202
        body = response.get_json()
        assert body["status"] == "queued"
        assert body["kind"] == "sonarr"
        proc.assert_called_once()
        assert proc.call_args.kwargs["canonical_path"] == "/data/tv/Foo/S01E01.mkv"
        assert proc.call_args.kwargs["source"] == "sonarr", (
            "source label flows into the Job UI source chip — silent re-tagging would mislead operators"
        )

    def test_radarr_payload_classified_correctly(self, client, auth_headers):
        # No pre-flight check anymore — the router creates a Job for every
        # webhook (even ones the orchestrator may later determine have no
        # owners). The seed is just defensive in case the test is later
        # extended to assert against the real dispatch path.
        with patch(
            "media_preview_generator.web.webhook_router.create_vendor_webhook_job",
            return_value="job-fake-12345678",
        ) as proc:
            response = client.post(
                "/api/webhooks/incoming",
                headers={**auth_headers, "Content-Type": "application/json"},
                data=json.dumps(
                    {
                        "eventType": "Download",
                        "movie": {"folderPath": "/data/movies/Bar"},
                        "movieFile": {"path": "/data/movies/Bar/Bar.mkv"},
                    }
                ),
            )

        assert response.status_code == 202
        assert response.get_json()["kind"] == "radarr"
        proc.assert_called_once()
        # Audit fix — also assert the canonical_path the route resolved
        # from the Radarr payload (folderPath + relativePath join). Without
        # this, a regression that called create_vendor_webhook_job with
        # the wrong path would pass (D34 pattern).
        assert proc.call_args.kwargs["canonical_path"] == "/data/movies/Bar/Bar.mkv"
        assert proc.call_args.kwargs["source"] == "radarr"


class TestJellyfinWebhook:
    def test_itemadded_with_servers_id_match(self, client, auth_headers, monkeypatch):
        _seed_servers(
            [
                {
                    "id": "jelly-1",
                    "type": "jellyfin",
                    "name": "Jellyfin",
                    "enabled": True,
                    "url": "http://jellyfin:8096",
                    "auth": {"method": "api_key", "api_key": "k"},
                    "libraries": [{"id": "1", "name": "TV", "remote_paths": ["/data/tv"], "enabled": True}],
                }
            ]
        )

        # Stub Jellyfin's path resolution.
        from media_preview_generator.servers.jellyfin import JellyfinServer

        monkeypatch.setattr(
            JellyfinServer,
            "resolve_item_to_remote_path",
            lambda self, item_id: "/data/tv/Show/S01E01.mkv",
        )

        with patch(
            "media_preview_generator.web.webhook_router.create_vendor_webhook_job",
            return_value="job-fake-12345678",
        ) as proc:
            response = client.post(
                "/api/webhooks/incoming",
                headers={**auth_headers, "Content-Type": "application/json"},
                data=json.dumps(
                    {
                        "NotificationType": "ItemAdded",
                        "ItemId": "jf-42",
                        "ItemType": "Episode",
                        "ServerId": "jelly-1",
                    }
                ),
            )

        assert response.status_code == 202
        body = response.get_json()
        assert body["kind"] == "jellyfin"
        proc.assert_called_once()
        assert proc.call_args.kwargs["item_id_by_server"] == {"jelly-1": "jf-42"}

    def test_irrelevant_event_returns_202(self, client, auth_headers):
        _seed_servers(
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

        response = client.post(
            "/api/webhooks/incoming",
            headers={**auth_headers, "Content-Type": "application/json"},
            data=json.dumps({"NotificationType": "PlaybackStart", "ItemId": "x", "ServerId": "jelly-1"}),
        )

        assert response.status_code == 202
        assert response.get_json()["status"] == "ignored"

    def test_unresolvable_item_returns_202(self, client, auth_headers, monkeypatch):
        """Item lookup returns no path → 202 ignored, no dispatch."""
        _seed_servers(
            [
                {
                    "id": "jelly-1",
                    "type": "jellyfin",
                    "name": "Jellyfin",
                    "enabled": True,
                    "url": "http://jellyfin:8096",
                    "auth": {"method": "api_key", "api_key": "k"},
                    "libraries": [{"id": "1", "name": "TV", "remote_paths": ["/data/tv"], "enabled": True}],
                }
            ]
        )

        from media_preview_generator.servers.jellyfin import JellyfinServer

        monkeypatch.setattr(
            JellyfinServer,
            "resolve_item_to_remote_path",
            lambda self, item_id: None,
        )

        with patch("media_preview_generator.web.webhook_router.create_vendor_webhook_job") as proc:
            response = client.post(
                "/api/webhooks/incoming",
                headers={**auth_headers, "Content-Type": "application/json"},
                data=json.dumps(
                    {
                        "NotificationType": "ItemAdded",
                        "ItemId": "missing",
                        "ItemType": "Episode",
                        "ServerId": "jelly-1",
                    }
                ),
            )

        assert response.status_code == 202
        proc.assert_not_called()

    def test_path_outside_configured_libraries_still_dispatches_via_hint(self, client, auth_headers, monkeypatch):
        """Vendor hint is authoritative even when the path's outside library roots.

        Background: a Jellyfin webhook always arrives with an item-id hint
        ({server_id: item_id}). We trust that hint over the registry's
        library-prefix matcher — Jellyfin clearly believes the item lives on
        that server, and the legacy ``_resolve_publishers`` already accepts
        hints as authoritative (see processing/multi_server.py lines 201-207).

        So a webhook with a hint always creates a Job; if the dispatcher
        decides there are no real owners after hitting the server, that's
        the Job's outcome — not something the pre-flight check rejects.
        Skipping at the pre-flight stage would silently drop legitimate
        webhooks for paths outside the registry's known roots.
        """
        _seed_servers(
            [
                {
                    "id": "jelly-1",
                    "type": "jellyfin",
                    "name": "Jellyfin",
                    "enabled": True,
                    "url": "http://jellyfin:8096",
                    "auth": {"method": "api_key", "api_key": "k"},
                    "libraries": [{"id": "1", "name": "TV", "remote_paths": ["/data/tv"], "enabled": True}],
                }
            ]
        )

        from media_preview_generator.servers.jellyfin import JellyfinServer

        monkeypatch.setattr(
            JellyfinServer,
            "resolve_item_to_remote_path",
            lambda self, item_id: "/somewhere/else/foo.mkv",
        )

        with patch(
            "media_preview_generator.web.webhook_router.create_vendor_webhook_job",
            return_value="job-fake-no-owners",
        ) as proc:
            response = client.post(
                "/api/webhooks/incoming",
                headers={**auth_headers, "Content-Type": "application/json"},
                data=json.dumps(
                    {
                        "NotificationType": "ItemAdded",
                        "ItemId": "jf-99",
                        "ItemType": "Movie",
                        "ServerId": "jelly-1",
                    }
                ),
            )

        assert response.status_code == 202
        body = response.get_json()
        assert body["status"] == "queued"
        # Hint is authoritative — webhook does create a job; the dispatcher
        # inside the job is responsible for the NO_OWNERS verdict if the
        # path turns out to be unpublishable on every owning server.
        proc.assert_called_once()

    def test_resolution_exception_returns_202(self, client, auth_headers, monkeypatch):
        """Vendor server raising during item lookup degrades gracefully."""
        _seed_servers(
            [
                {
                    "id": "jelly-1",
                    "type": "jellyfin",
                    "name": "Jellyfin",
                    "enabled": True,
                    "url": "http://jellyfin:8096",
                    "auth": {"method": "api_key", "api_key": "k"},
                    "libraries": [{"id": "1", "name": "TV", "remote_paths": ["/data/tv"], "enabled": True}],
                }
            ]
        )

        from media_preview_generator.servers.jellyfin import JellyfinServer

        def boom(self, item_id):
            raise RuntimeError("jellyfin api unreachable")

        monkeypatch.setattr(JellyfinServer, "resolve_item_to_remote_path", boom)

        with patch("media_preview_generator.web.webhook_router.create_vendor_webhook_job") as proc:
            response = client.post(
                "/api/webhooks/incoming",
                headers={**auth_headers, "Content-Type": "application/json"},
                data=json.dumps(
                    {
                        "NotificationType": "ItemAdded",
                        "ItemId": "jf-1",
                        "ItemType": "Episode",
                        "ServerId": "jelly-1",
                    }
                ),
            )

        # Accepted but ignored — the webhook is well-formed, the failure is
        # transient on the vendor side. The user's webhook plugin shouldn't
        # interpret this as needing a retry storm.
        assert response.status_code == 202
        proc.assert_not_called()

    def test_path_mapping_applied_to_jellyfin_payload(self, client, auth_headers, monkeypatch):
        """The configured ``path_mappings`` translate Jellyfin remote path → local."""
        _seed_servers(
            [
                {
                    "id": "jelly-1",
                    "type": "jellyfin",
                    "name": "Jellyfin",
                    "enabled": True,
                    "url": "http://jellyfin:8096",
                    "auth": {"method": "api_key", "api_key": "k"},
                    "libraries": [
                        {
                            "id": "1",
                            "name": "TV",
                            "remote_paths": ["/jf/data/tv"],
                            "enabled": True,
                        }
                    ],
                    "path_mappings": [{"remote_prefix": "/jf/data", "local_prefix": "/local/data"}],
                }
            ]
        )

        from media_preview_generator.servers.jellyfin import JellyfinServer

        monkeypatch.setattr(
            JellyfinServer,
            "resolve_item_to_remote_path",
            lambda self, item_id: "/jf/data/tv/Foo/S01E01.mkv",
        )

        with patch(
            "media_preview_generator.web.webhook_router.create_vendor_webhook_job",
            return_value="job-fake-12345678",
        ) as proc:
            response = client.post(
                "/api/webhooks/incoming",
                headers={**auth_headers, "Content-Type": "application/json"},
                data=json.dumps(
                    {
                        "NotificationType": "ItemAdded",
                        "ItemId": "jf-1",
                        "ItemType": "Episode",
                        "ServerId": "jelly-1",
                    }
                ),
            )

        assert response.status_code == 202
        proc.assert_called_once()
        assert proc.call_args.kwargs["canonical_path"] == "/local/data/tv/Foo/S01E01.mkv"


class TestEmbyWebhook:
    def test_library_new_event(self, client, auth_headers, monkeypatch):
        _seed_servers(
            [
                {
                    "id": "emby-1",
                    "type": "emby",
                    "name": "Emby",
                    "enabled": True,
                    "url": "http://emby:8096",
                    "auth": {"method": "api_key", "api_key": "k"},
                    "libraries": [{"id": "1", "name": "Movies", "remote_paths": ["/em/movies"], "enabled": True}],
                    "path_mappings": [{"remote_prefix": "/em", "local_prefix": "/data"}],
                }
            ]
        )

        from media_preview_generator.servers.emby import EmbyServer

        monkeypatch.setattr(
            EmbyServer,
            "resolve_item_to_remote_path",
            lambda self, item_id: "/em/movies/Foo.mkv",
        )

        with patch(
            "media_preview_generator.web.webhook_router.create_vendor_webhook_job",
            return_value="job-fake-12345678",
        ) as proc:
            response = client.post(
                "/api/webhooks/incoming",
                headers={**auth_headers, "Content-Type": "application/json"},
                data=json.dumps(
                    {
                        "Event": "library.new",
                        "Item": {"Id": "em-42"},
                        "Server": {"Id": "emby-1"},
                    }
                ),
            )

        assert response.status_code == 202
        body = response.get_json()
        assert body["kind"] == "emby"
        proc.assert_called_once()
        # Path mapping translated /em/movies/Foo.mkv -> /data/movies/Foo.mkv.
        assert proc.call_args.kwargs["canonical_path"] == "/data/movies/Foo.mkv"

    def test_per_server_url_picks_the_named_server_when_two_emby_servers_exist(self, client, auth_headers, monkeypatch):
        """The URL's id is ours, not Emby's ServerId; with two Emby servers it must still pick the named one."""

        def emby(server_id: str, local: str) -> dict:
            return {
                "id": server_id,
                "type": "emby",
                "name": server_id,
                "enabled": True,
                "url": f"http://{server_id}:8096",
                "auth": {"method": "api_key", "api_key": "k"},
                "libraries": [{"id": "1", "name": "Movies", "remote_paths": ["/em/movies"], "enabled": True}],
                "path_mappings": [{"remote_prefix": "/em", "local_prefix": local}],
            }

        _seed_servers([emby("emby-1", "/one"), emby("emby-2", "/two")])

        from media_preview_generator.servers.emby import EmbyServer

        monkeypatch.setattr(EmbyServer, "resolve_item_to_remote_path", lambda self, item_id: "/em/movies/Foo.mkv")

        with patch(
            "media_preview_generator.web.webhook_router.create_vendor_webhook_job",
            return_value="job-fake-12345678",
        ) as proc:
            response = client.post(
                "/api/webhooks/server/emby-2",
                headers={**auth_headers, "Content-Type": "application/json"},
                data=json.dumps(
                    {"Event": "library.new", "Item": {"Id": "em-42"}, "Server": {"Id": "vendor-server-id"}}
                ),
            )

        assert response.status_code == 202, response.get_data(as_text=True)
        proc.assert_called_once()
        assert proc.call_args.kwargs["server_id_filter"] == "emby-2"
        assert proc.call_args.kwargs["canonical_path"] == "/two/movies/Foo.mkv"

    def test_per_server_url_ignores_another_vendors_payload(self, client, auth_headers):
        _seed_servers(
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
        plex_payload = {"event": "library.new", "Metadata": {"ratingKey": "1", "title": "Foo", "type": "movie"}}

        with patch("media_preview_generator.web.webhook_router.create_vendor_webhook_job") as proc:
            response = client.post(
                "/api/webhooks/server/emby-1",
                headers=auth_headers,
                data={"payload": json.dumps(plex_payload)},
                content_type="multipart/form-data",
            )

        assert response.status_code == 202
        assert response.get_json()["status"] == "ignored"
        proc.assert_not_called()

    def test_irrelevant_event_returns_202(self, client, auth_headers):
        """Emby's playback events shouldn't trigger preview work."""
        _seed_servers(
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
            "/api/webhooks/incoming",
            headers={**auth_headers, "Content-Type": "application/json"},
            data=json.dumps(
                {
                    "Event": "playback.start",
                    "Item": {"Id": "x"},
                    "Server": {"Id": "emby-1"},
                }
            ),
        )

        assert response.status_code == 202
        assert response.get_json()["status"] == "ignored"

    def test_unresolvable_item_returns_202(self, client, auth_headers, monkeypatch):
        """Emby item resolution returning None → 202 with no dispatch."""
        _seed_servers(
            [
                {
                    "id": "emby-1",
                    "type": "emby",
                    "name": "Emby",
                    "enabled": True,
                    "url": "http://emby:8096",
                    "auth": {"method": "api_key", "api_key": "k"},
                    "libraries": [{"id": "1", "name": "Movies", "remote_paths": ["/em/movies"], "enabled": True}],
                }
            ]
        )

        from media_preview_generator.servers.emby import EmbyServer

        monkeypatch.setattr(
            EmbyServer,
            "resolve_item_to_remote_path",
            lambda self, item_id: None,
        )

        with patch("media_preview_generator.web.webhook_router.create_vendor_webhook_job") as proc:
            response = client.post(
                "/api/webhooks/incoming",
                headers={**auth_headers, "Content-Type": "application/json"},
                data=json.dumps(
                    {
                        "Event": "library.new",
                        "Item": {"Id": "missing"},
                        "Server": {"Id": "emby-1"},
                    }
                ),
            )

        assert response.status_code == 202
        proc.assert_not_called()

    def test_resolution_exception_returns_202(self, client, auth_headers, monkeypatch):
        """Vendor server raising during item lookup degrades gracefully on Emby."""
        _seed_servers(
            [
                {
                    "id": "emby-1",
                    "type": "emby",
                    "name": "Emby",
                    "enabled": True,
                    "url": "http://emby:8096",
                    "auth": {"method": "api_key", "api_key": "k"},
                    "libraries": [{"id": "1", "name": "Movies", "remote_paths": ["/em/movies"], "enabled": True}],
                }
            ]
        )

        from media_preview_generator.servers.emby import EmbyServer

        def boom(self, item_id):
            raise RuntimeError("emby api unreachable")

        monkeypatch.setattr(EmbyServer, "resolve_item_to_remote_path", boom)

        with patch("media_preview_generator.web.webhook_router.create_vendor_webhook_job") as proc:
            response = client.post(
                "/api/webhooks/incoming",
                headers={**auth_headers, "Content-Type": "application/json"},
                data=json.dumps(
                    {
                        "Event": "library.new",
                        "Item": {"Id": "em-1"},
                        "Server": {"Id": "emby-1"},
                    }
                ),
            )

        assert response.status_code == 202
        proc.assert_not_called()

    def test_two_emby_servers_route_by_server_id(self, client, auth_headers, monkeypatch):
        """Two Emby servers configured — payload's ``Server.Id`` picks the right one."""
        _seed_servers(
            [
                {
                    "id": "uuid-emby-A",
                    "type": "emby",
                    "name": "Emby A",
                    "enabled": True,
                    "url": "http://a:8096",
                    "auth": {"method": "api_key", "api_key": "k"},
                    "server_identity": "emby-id-A",
                    "libraries": [{"id": "1", "name": "Movies", "remote_paths": ["/data/movies"], "enabled": True}],
                },
                {
                    "id": "uuid-emby-B",
                    "type": "emby",
                    "name": "Emby B",
                    "enabled": True,
                    "url": "http://b:8096",
                    "auth": {"method": "api_key", "api_key": "k"},
                    "server_identity": "emby-id-B",
                    "libraries": [{"id": "1", "name": "Movies", "remote_paths": ["/data/movies"], "enabled": True}],
                },
            ]
        )

        from media_preview_generator.servers.emby import EmbyServer

        monkeypatch.setattr(
            EmbyServer,
            "resolve_item_to_remote_path",
            lambda self, item_id: "/data/movies/Foo.mkv",
        )

        with patch(
            "media_preview_generator.web.webhook_router.create_vendor_webhook_job",
            return_value="job-fake-12345678",
        ) as proc:
            response = client.post(
                "/api/webhooks/incoming",
                headers={**auth_headers, "Content-Type": "application/json"},
                data=json.dumps(
                    {
                        "Event": "library.new",
                        "Item": {"Id": "em-42"},
                        "Server": {"Id": "emby-id-B"},
                    }
                ),
            )

        assert response.status_code == 202
        proc.assert_called_once()
        # Hint dict only carries the matched server's local id.
        assert proc.call_args.kwargs["item_id_by_server"] == {"uuid-emby-B": "em-42"}


class TestPlexWebhook:
    """D31 — assert that for a Plex-native multipart webhook, the resulting
    ``item_id_by_server`` value is the BARE ratingKey, NOT the URL form
    ``/library/metadata/<id>``. This is the router-layer site of the D31
    bug: if ``parse_webhook`` ever again stores the URL form here, downstream
    ``PlexBundleAdapter.compute_output_paths`` builds
    ``/library/metadata//library/metadata/<id>/tree`` → 404 → silent
    "skipped_not_indexed" lie on every Sonarr/Radarr → Plex webhook for days.
    """

    def _seed_plex_server(self):
        _seed_servers(
            [
                {
                    "id": "plex-1",
                    "type": "plex",
                    "name": "Plex",
                    "enabled": True,
                    "url": "http://plex:32400",
                    "auth": {"token": "tok"},
                    "libraries": [
                        {"id": "1", "name": "Movies", "remote_paths": ["/data/movies"], "enabled": True},
                    ],
                }
            ]
        )

    def test_item_id_by_server_is_bare_rating_key(self, client, auth_headers, monkeypatch):
        """Plex webhook -> router stores BARE ratingKey in item_id_by_server."""
        from media_preview_generator.servers.plex import PlexServer

        self._seed_plex_server()
        # Stub the per-version path-resolution so we can assert on the item_id
        # without caring how Plex would actually resolve the file. The router
        # now fans out via resolve_item_to_remote_paths (plural); a single
        # version returns one (bare-ratingKey, path) pair.
        monkeypatch.setattr(
            PlexServer,
            "resolve_item_to_remote_paths",
            lambda self, item_id: [(str(item_id).rsplit("/", 1)[-1], "/data/movies/Foo.mkv")],
        )

        plex_payload = {
            "event": "library.new",
            "Metadata": {
                "ratingKey": "557676",
                "title": "Foo",
                "type": "movie",
            },
        }
        with patch(
            "media_preview_generator.web.webhook_router.create_vendor_webhook_job",
            return_value="job-fake-12345678",
        ) as proc:
            response = client.post(
                "/api/webhooks/incoming",
                headers=auth_headers,
                data={"payload": json.dumps(plex_payload)},
                content_type="multipart/form-data",
            )

        assert response.status_code == 202, response.get_data(as_text=True)
        assert response.get_json()["kind"] == "plex"
        proc.assert_called_once()
        item_id_by_server = proc.call_args.kwargs["item_id_by_server"]
        assert item_id_by_server == {"plex-1": "557676"}, (
            f"D31 regression — expected bare ratingKey, got {item_id_by_server!r}. "
            "URL form like '/library/metadata/557676' would double-prefix downstream."
        )
        bare_id = item_id_by_server["plex-1"]
        assert "/" not in bare_id, (
            f"item_id contains '/' ({bare_id!r}) — would yield '/library/metadata//library/metadata/...' on /tree query"
        )
        assert not bare_id.startswith("/library/metadata/"), "item_id is in URL form — D31 root-cause shape"

    def test_multi_version_webhook_fans_out_one_job_per_version(self, client, auth_headers, monkeypatch):
        """A native webhook for a MULTI-version item must dispatch one Job per
        version (the webhook analog of the #268 scan fix). Single-version
        responses are unchanged; only multi-version returns an aggregate.
        """
        from media_preview_generator.servers.plex import PlexServer

        self._seed_plex_server()
        # Two versions resolved for the one ratingKey (1080p + 4K), bare id each.
        monkeypatch.setattr(
            PlexServer,
            "resolve_item_to_remote_paths",
            lambda self, item_id: [
                ("557676", "/data/movies/Foo-1080p.mkv"),
                ("557676", "/data/movies/Foo-2160p.mkv"),
            ],
        )
        plex_payload = {"event": "library.new", "Metadata": {"ratingKey": "557676", "title": "Foo", "type": "movie"}}

        with patch(
            "media_preview_generator.web.webhook_router.create_vendor_webhook_job",
            side_effect=["job-aaaa1111", "job-bbbb2222"],
        ) as proc:
            response = client.post(
                "/api/webhooks/incoming",
                headers=auth_headers,
                data={"payload": json.dumps(plex_payload)},
                content_type="multipart/form-data",
            )

        assert response.status_code == 202, response.get_data(as_text=True)
        body = response.get_json()
        assert body["status"] == "queued"
        assert body["version_count"] == 2
        assert len(body["jobs"]) == 2
        # One create call per version, each with that version's distinct path.
        assert proc.call_count == 2
        dispatched_paths = {c.kwargs["canonical_path"] for c in proc.call_args_list}
        assert dispatched_paths == {"/data/movies/Foo-1080p.mkv", "/data/movies/Foo-2160p.mkv"}
        # Each version forwards the bare-ratingKey hint (load-bearing for
        # the bundle-hash / off-media GUID selection downstream).
        for c in proc.call_args_list:
            assert c.kwargs["item_id_by_server"] == {"plex-1": "557676"}

    def test_non_library_new_event_returns_202(self, client, auth_headers):
        """Playback-state events (media.play etc.) must NOT dispatch."""
        self._seed_plex_server()
        plex_payload = {"event": "media.play", "Metadata": {"ratingKey": "1"}}
        with patch(
            "media_preview_generator.web.webhook_router.create_vendor_webhook_job",
            return_value="job-fake-12345678",
        ) as proc:
            response = client.post(
                "/api/webhooks/incoming",
                headers=auth_headers,
                data={"payload": json.dumps(plex_payload)},
                content_type="multipart/form-data",
            )

        # router treats parse_webhook -> None as "irrelevant", returning 202 not 200.
        assert response.status_code == 202, response.get_data(as_text=True)
        proc.assert_not_called()


class TestPathFirstWebhook:
    def test_simple_path_dispatch(self, client, auth_headers):
        # No pre-flight check anymore — every webhook becomes a Job.
        with patch(
            "media_preview_generator.web.webhook_router.create_vendor_webhook_job",
            return_value="job-fake-12345678",
        ) as proc:
            response = client.post(
                "/api/webhooks/incoming",
                headers={**auth_headers, "Content-Type": "application/json"},
                data=json.dumps({"path": "/data/tv/Show/S01E01.mkv"}),
            )

        assert response.status_code == 202
        body = response.get_json()
        assert body["kind"] == "path"
        assert proc.call_count == 1, f"expected exactly one job creation, got {proc.call_count}"

        # Pin the kwargs the SUT controls — that the path the user posted
        # round-trips into ``canonical_path`` and that the originator
        # ``source`` is the path-first kind, not (e.g.) an autodetected
        # vendor that would change retry/de-dup semantics downstream.
        call = proc.call_args
        assert call.kwargs["source"] == "path", (
            f"path-first webhooks must dispatch with source='path'; got {call.kwargs.get('source')!r}"
        )
        assert call.kwargs["canonical_path"] == "/data/tv/Show/S01E01.mkv", (
            f"posted path must reach create_vendor_webhook_job verbatim; "
            f"got canonical_path={call.kwargs.get('canonical_path')!r}"
        )
        # No vendor item-id hints for raw path-first dispatch.
        assert call.kwargs.get("item_id_by_server") in ({}, None), (
            f"path-first dispatch should carry no item_id hints; got {call.kwargs.get('item_id_by_server')!r}"
        )


class TestWebhookPrefixTranslationReachesOwnerCheck:
    """Guards against a silently dropped 202 webhook.

    Background: the original ``no_owners`` pre-flight check ran against
    the RAW webhook payload path WITHOUT applying ``webhook_prefixes``.
    Sonarr installs that translate ``/data/tv → /mnt/data/tv`` got 202s
    silently because the pre-flight thought no server owned ``/data/tv``
    (true; the local owner is ``/mnt/data/tv``). The fix removed the
    pre-flight entirely; the orchestrator (which DOES apply prefixes via
    ``_log_webhook_owning_servers``) now decides ownership inside the
    Job.

    These tests pin the post-fix behaviour: every webhook payload
    becomes a Job, regardless of whether the path appears to be owned
    or not. A regression that re-introduces a path-based pre-flight
    would fail the first test loudly.
    """

    def test_webhook_with_remote_form_path_and_prefix_mapping_creates_job(self, client, auth_headers):
        """Server has ``webhook_prefixes=[("/data/tv", "/mnt/data/tv")]``;
        webhook arrives with raw ``/data/tv/...`` path. Must create a Job
        — pre-fix would have 202'd with ``ignored_no_owners`` because the
        path didn't match the local prefix.

        Asserts on the response shape (kind=path, status=queued, job_id
        present) AND that ``create_vendor_webhook_job`` was called with the
        exact remote-form canonical path. The orchestrator handles the
        translation downstream — the router's job is to NOT drop.
        """
        # Pre-seed a server with a prefix mapping that would have triggered
        # the old pre-flight bug. We don't even need to verify the mapping
        # is applied here (orchestrator's job); we just need to confirm the
        # router doesn't 202-drop based on path inspection.
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        sm.update(
            {
                "media_servers": [
                    {
                        "id": "plex-1",
                        "type": "plex",
                        "name": "Plex",
                        "enabled": True,
                        "url": "http://plex:32400",
                        "auth": {"token": "tok"},
                        "libraries": [{"id": "1", "name": "TV", "enabled": True}],
                        "path_mappings": [
                            {
                                "remote_prefix": "/data/tv",
                                "local_prefix": "/mnt/data/tv",
                                "webhook_prefixes": ["/data/tv"],
                            }
                        ],
                        "exclude_paths": [],
                    }
                ],
            }
        )

        with patch(
            "media_preview_generator.web.webhook_router.create_vendor_webhook_job",
            return_value="job-fake-87654321",
        ) as proc:
            response = client.post(
                "/api/webhooks/incoming",
                headers={**auth_headers, "Content-Type": "application/json"},
                data=json.dumps({"path": "/data/tv/Show/S01E01.mkv"}),
            )

        assert response.status_code == 202, (
            f"Webhook with remote-form path + prefix mapping must create a Job (status 202 queued), "
            f"NOT a silent ignored_no_owners drop. Got {response.status_code}; "
            f"body: {response.get_json()!r}. The 70275e9 silent-drop bug class would surface as "
            f"'ignored_no_owners' status with the fix reverted."
        )
        body = response.get_json()
        assert body["status"] == "queued", (
            f"Expected status='queued' (Job created); got {body.get('status')!r}. "
            f"'ignored_no_owners' here = the pre-flight regression has returned."
        )
        assert "job_id" in body and body["job_id"]
        assert body["kind"] == "path"

        # The router must have called create_vendor_webhook_job with the
        # raw remote-form path — translation happens downstream.
        proc.assert_called_once()
        kwargs = proc.call_args.kwargs
        assert kwargs.get("canonical_path") == "/data/tv/Show/S01E01.mkv", (
            f"Router should pass the raw payload path to the orchestrator; "
            f"got canonical_path={kwargs.get('canonical_path')!r}"
        )

    def test_webhook_with_unrecognised_path_still_creates_job_no_silent_drop(self, client, auth_headers):
        """Even when no server's path_mappings match, the router must still
        create a Job. The orchestrator will log a clear "no owners" message
        in the Job log (visible to user), NOT a silent 202 that the user
        only finds when nothing happens.

        Pre-fix: this scenario was ``ignored_no_owners`` — the user got
        no Job in the UI and no clear feedback that the webhook was
        dropped. Post-fix: a Job appears + the user can read its log to
        see exactly why no publishers fired.
        """
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        sm.update(
            {
                "media_servers": [
                    {
                        "id": "plex-1",
                        "type": "plex",
                        "name": "Plex",
                        "enabled": True,
                        "url": "http://plex:32400",
                        "auth": {"token": "tok"},
                        "libraries": [{"id": "1", "name": "TV", "enabled": True}],
                        "path_mappings": [
                            {
                                "remote_prefix": "/somewhere/else",
                                "local_prefix": "/mnt/elsewhere",
                            }
                        ],
                        "exclude_paths": [],
                    }
                ],
            }
        )

        with patch(
            "media_preview_generator.web.webhook_router.create_vendor_webhook_job",
            return_value="job-fake-99999999",
        ) as proc:
            response = client.post(
                "/api/webhooks/incoming",
                headers={**auth_headers, "Content-Type": "application/json"},
                data=json.dumps({"path": "/random/path/x.mkv"}),
            )

        # Job IS created — the 202 is "queued", NOT "ignored_no_owners".
        assert response.status_code == 202
        body = response.get_json()
        assert body["status"] == "queued", (
            f"Even with no matching server, the router must queue a Job for visibility "
            f"(orchestrator decides ownership inside the Job log). Got {body.get('status')!r}."
        )
        proc.assert_called_once()


class TestUnknownPayload:
    def test_returns_400(self, client, auth_headers):
        """Unknown payload returns 400 with body identifying why.

        Audit fix — was status-code-only. A regression that returned 400 with
        a misleading or empty body would pass. Production returns
        ``{"status": "ignored", "reason": "<parse_error or 'unrecognised'>"}``.
        """
        response = client.post(
            "/api/webhooks/incoming",
            headers={**auth_headers, "Content-Type": "application/json"},
            data=json.dumps({"random": "noise"}),
        )
        assert response.status_code == 400
        body = response.get_json() or {}
        assert body.get("status") == "ignored", f"Expected body.status=='ignored'; got {body!r}"
        # Production returns "unrecognised" or a parse error message — pin the
        # canonical anchor so a regression that emitted "" or "ok" fails.
        reason = body.get("reason") or ""
        assert "unrecognised" in reason or "payload matches no known server type" in reason, (
            f"Expected body.reason to identify the unrecognised payload; got {reason!r}"
        )


class TestPerServerFallback:
    def test_returns_404_for_unconfigured_server(self, client, auth_headers):
        """Unconfigured server returns 404 naming the missing server id.

        Audit fix — was status-code-only. Production returns
        ``{"status": "ignored", "reason": "server 'nope' not configured"}``.
        Pin the body so a regression that returned 404 with an empty/misleading
        body fails.
        """
        _seed_servers([])
        response = client.post(
            "/api/webhooks/server/nope",
            headers={**auth_headers, "Content-Type": "application/json"},
            data=json.dumps({"path": "/x.mkv"}),
        )
        assert response.status_code == 404
        body = response.get_json() or {}
        assert body.get("status") == "ignored", f"Expected body.status=='ignored'; got {body!r}"
        reason = body.get("reason") or ""
        # Pin the unconfigured server id ("nope") in the reason — a regression
        # that conflated server ids would fail.
        assert "nope" in reason and "not configured" in reason, (
            f"Expected body.reason to name the unconfigured server 'nope' and 'not configured'; got {reason!r}"
        )

    def test_per_server_url_pins_dispatch_to_one_server(self, client, auth_headers):
        """B2: posting to /api/webhooks/server/<id> must scope dispatch to
        only that server, even when sibling servers also own the path.

        Without ``server_id_filter`` a Plex+Jellyfin install would publish
        twice for the same webhook — surprising given the URL's intent.
        """
        _seed_servers(
            [
                {
                    "id": "plex-A",
                    "type": "plex",
                    "name": "Plex A",
                    "enabled": True,
                    "url": "http://plex:32400",
                    "auth": {"token": "tok"},
                    "libraries": [{"id": "1", "name": "Movies", "remote_paths": ["/data/movies"], "enabled": True}],
                },
                {
                    "id": "jelly-1",
                    "type": "jellyfin",
                    "name": "Jellyfin",
                    "enabled": True,
                    "url": "http://jelly:8096",
                    "auth": {"method": "api_key", "api_key": "k"},
                    "libraries": [{"id": "1", "name": "Movies", "remote_paths": ["/data/movies"], "enabled": True}],
                },
            ]
        )

        with patch(
            "media_preview_generator.web.webhook_router.create_vendor_webhook_job",
            return_value="job-fake-12345678",
        ) as proc:
            response = client.post(
                "/api/webhooks/server/plex-A",
                headers={**auth_headers, "Content-Type": "application/json"},
                data=json.dumps({"path": "/data/movies/Foo.mkv"}),
            )

        assert response.status_code == 202
        proc.assert_called_once()
        assert proc.call_args.kwargs["server_id_filter"] == "plex-A"

    def test_per_server_url_pins_every_version_of_a_multi_version_item(self, client, auth_headers, monkeypatch):
        """Per-server pinning must hold for EVERY version of a multi-version
        item — not just the first. Guards the fan-out from dropping
        server_id_filter on the 2nd+ version (the highest-risk regression)."""
        from media_preview_generator.servers.plex import PlexServer

        _seed_servers(
            [
                {
                    "id": "plex-A",
                    "type": "plex",
                    "name": "Plex A",
                    "enabled": True,
                    "url": "http://plex:32400",
                    "auth": {"token": "tok"},
                    "libraries": [{"id": "1", "name": "Movies", "remote_paths": ["/data/movies"], "enabled": True}],
                },
            ]
        )
        monkeypatch.setattr(
            PlexServer,
            "resolve_item_to_remote_paths",
            lambda self, item_id: [
                ("557676", "/data/movies/Foo-1080p.mkv"),
                ("557676", "/data/movies/Foo-2160p.mkv"),
            ],
        )
        plex_payload = {"event": "library.new", "Metadata": {"ratingKey": "557676", "title": "Foo", "type": "movie"}}

        with patch(
            "media_preview_generator.web.webhook_router.create_vendor_webhook_job",
            side_effect=["job-a", "job-b"],
        ) as proc:
            response = client.post(
                "/api/webhooks/server/plex-A",
                headers=auth_headers,
                data={"payload": json.dumps(plex_payload)},
                content_type="multipart/form-data",
            )

        assert response.status_code == 202, response.get_data(as_text=True)
        assert proc.call_count == 2
        # EVERY version's job must carry the pin — not just the first.
        assert all(c.kwargs["server_id_filter"] == "plex-A" for c in proc.call_args_list)

    def test_jellyfin_item_id_webhook_fans_out_with_distinct_guids(self, client, auth_headers, monkeypatch):
        """Router × Jellyfin multi-version: each version dispatched with its OWN
        MediaSource GUID hint (off-media keys on it)."""
        from media_preview_generator.servers.jellyfin import JellyfinServer

        _seed_servers(
            [
                {
                    "id": "jelly-1",
                    "type": "jellyfin",
                    "name": "Jellyfin",
                    "enabled": True,
                    "url": "http://jelly:8096",
                    "auth": {"method": "api_key", "api_key": "k"},
                    "libraries": [{"id": "1", "name": "Movies", "remote_paths": ["/data/movies"], "enabled": True}],
                },
            ]
        )
        monkeypatch.setattr(
            JellyfinServer,
            "resolve_item_to_remote_paths",
            lambda self, item_id: [("9895", "/data/movies/Multi-2160p.mkv"), ("afc0", "/data/movies/Multi-1080p.mkv")],
        )
        payload = {"NotificationType": "ItemAdded", "ItemId": "9895", "ItemType": "Movie"}

        with patch(
            "media_preview_generator.web.webhook_router.create_vendor_webhook_job",
            side_effect=["job-a", "job-b"],
        ) as proc:
            response = client.post(
                "/api/webhooks/incoming",
                headers={**auth_headers, "Content-Type": "application/json"},
                data=json.dumps(payload),
            )

        assert response.status_code == 202, response.get_data(as_text=True)
        assert proc.call_count == 2
        hints = {frozenset(c.kwargs["item_id_by_server"].items()) for c in proc.call_args_list}
        assert hints == {frozenset({"jelly-1": "9895"}.items()), frozenset({"jelly-1": "afc0"}.items())}

    def test_emby_item_id_webhook_does_not_fan_out(self, client, auth_headers, monkeypatch):
        """Router × Emby: versions are separate item-ids, so an item-id webhook
        resolves to ONE source → single job, NO fan-out aggregate."""
        from media_preview_generator.servers.emby import EmbyServer

        _seed_servers(
            [
                {
                    "id": "emby-1",
                    "type": "emby",
                    "name": "Emby",
                    "enabled": True,
                    "url": "http://emby:8096",
                    "auth": {"method": "api_key", "api_key": "k"},
                    "libraries": [{"id": "1", "name": "Movies", "remote_paths": ["/data/movies"], "enabled": True}],
                },
            ]
        )
        monkeypatch.setattr(
            EmbyServer,
            "resolve_item_to_remote_paths",
            lambda self, item_id: [("513287", "/data/movies/Solo.mkv")],
        )
        # Emby plugin shape: top-level Event + a Server block (classifier signature).
        payload = {"Event": "library.new", "Item": {"Id": "513287"}, "Server": {"Id": "srv"}}

        with patch(
            "media_preview_generator.web.webhook_router.create_vendor_webhook_job",
            return_value="job-single",
        ) as proc:
            response = client.post(
                "/api/webhooks/incoming",
                headers={**auth_headers, "Content-Type": "application/json"},
                data=json.dumps(payload),
            )

        assert response.status_code == 202, response.get_data(as_text=True)
        body = response.get_json()
        proc.assert_called_once()
        assert body["status"] == "queued"
        assert "version_count" not in body, "single-source Emby webhook must use the single-job response, not fan-out"

    def test_universal_url_does_not_pin_dispatch(self, client, auth_headers):
        """Sanity: the universal /api/webhooks/incoming endpoint should
        NOT pass a ``server_id_filter`` — that's the per-server URL's job.
        """
        _seed_servers(
            [
                {
                    "id": "plex-A",
                    "type": "plex",
                    "name": "Plex A",
                    "enabled": True,
                    "url": "http://plex:32400",
                    "auth": {"token": "tok"},
                    "libraries": [{"id": "1", "name": "Movies", "remote_paths": ["/data/movies"], "enabled": True}],
                },
            ]
        )

        with patch(
            "media_preview_generator.web.webhook_router.create_vendor_webhook_job",
            return_value="job-fake-12345678",
        ) as proc:
            response = client.post(
                "/api/webhooks/incoming",
                headers={**auth_headers, "Content-Type": "application/json"},
                data=json.dumps({"path": "/data/movies/Foo.mkv"}),
            )

        assert response.status_code == 202
        proc.assert_called_once()
        assert proc.call_args.kwargs.get("server_id_filter") is None


class TestServerIdentityRouting:
    """Verify multi-server-of-same-vendor routing uses the captured
    ``server_identity`` rather than the locally-generated UUID.

    Two Jellyfin servers configured; only the one whose
    ``server_identity`` matches the inbound payload's ``ServerId``
    should receive the dispatch.
    """

    def test_inbound_jellyfin_routes_to_matching_identity(self, client, auth_headers, monkeypatch):
        _seed_servers(
            [
                {
                    "id": "uuid-jelly-A",
                    "type": "jellyfin",
                    "name": "Jellyfin A",
                    "enabled": True,
                    "url": "http://a:8096",
                    "auth": {"method": "api_key", "api_key": "k"},
                    "server_identity": "jf-server-id-A",
                    "libraries": [{"id": "1", "name": "TV", "remote_paths": ["/data/tv"], "enabled": True}],
                },
                {
                    "id": "uuid-jelly-B",
                    "type": "jellyfin",
                    "name": "Jellyfin B",
                    "enabled": True,
                    "url": "http://b:8096",
                    "auth": {"method": "api_key", "api_key": "k"},
                    "server_identity": "jf-server-id-B",
                    "libraries": [{"id": "1", "name": "TV", "remote_paths": ["/data/tv"], "enabled": True}],
                },
            ]
        )

        from media_preview_generator.servers.jellyfin import JellyfinServer

        monkeypatch.setattr(
            JellyfinServer,
            "resolve_item_to_remote_path",
            lambda self, item_id: "/data/tv/Show/S01E01.mkv",
        )

        with patch(
            "media_preview_generator.web.webhook_router.create_vendor_webhook_job",
            return_value="job-fake-12345678",
        ) as proc:
            response = client.post(
                "/api/webhooks/incoming",
                headers={**auth_headers, "Content-Type": "application/json"},
                data=json.dumps(
                    {
                        "NotificationType": "ItemAdded",
                        "ItemId": "jf-42",
                        "ItemType": "Episode",
                        "ServerId": "jf-server-id-B",
                    }
                ),
            )

        assert response.status_code == 202
        proc.assert_called_once()
        # Only the matching server's id should appear in the hint dict.
        hints = proc.call_args.kwargs["item_id_by_server"]
        assert hints == {"uuid-jelly-B": "jf-42"}

    def test_inbound_with_unknown_identity_when_multiple_configured(self, client, auth_headers):
        _seed_servers(
            [
                {
                    "id": "uuid-jelly-A",
                    "type": "jellyfin",
                    "name": "Jellyfin A",
                    "enabled": True,
                    "url": "http://a:8096",
                    "auth": {},
                    "server_identity": "jf-server-id-A",
                },
                {
                    "id": "uuid-jelly-B",
                    "type": "jellyfin",
                    "name": "Jellyfin B",
                    "enabled": True,
                    "url": "http://b:8096",
                    "auth": {},
                    "server_identity": "jf-server-id-B",
                },
            ]
        )

        response = client.post(
            "/api/webhooks/incoming",
            headers={**auth_headers, "Content-Type": "application/json"},
            data=json.dumps(
                {
                    "NotificationType": "ItemAdded",
                    "ItemId": "jf-42",
                    "ItemType": "Episode",
                    "ServerId": "jf-server-id-UNKNOWN",
                }
            ),
        )

        # No identity matches; ambiguous fallback (>1 candidate of this
        # type) → router can't safely pick one. The handler returns 202
        # for "could not match a configured server" rather than 200.
        # Audit fix — also assert the body explicitly says "ignored" so a
        # regression that silently routed to server A wouldn't pass.
        assert response.status_code == 202
        body = response.get_json() or {}
        assert body.get("status") == "ignored", (
            f"router silently picked a server despite ambiguous identity — body={body!r}"
        )

    def test_identity_collision_refuses_to_route(self, client, auth_headers):
        """Two configured servers share the same ``server_identity``
        (cloned-VM scenario). Router must refuse rather than silently
        picking the first match — the dispatch could go to the wrong
        server's plex_config_folder and never appear in the user's UI."""
        _seed_servers(
            [
                {
                    "id": "uuid-jelly-A",
                    "type": "jellyfin",
                    "name": "Jellyfin A",
                    "enabled": True,
                    "url": "http://a:8096",
                    "auth": {},
                    # SAME server_identity as B (cloned VM).
                    "server_identity": "jf-cloned-id",
                },
                {
                    "id": "uuid-jelly-B",
                    "type": "jellyfin",
                    "name": "Jellyfin B",
                    "enabled": True,
                    "url": "http://b:8096",
                    "auth": {},
                    "server_identity": "jf-cloned-id",
                },
            ]
        )

        response = client.post(
            "/api/webhooks/incoming",
            headers={**auth_headers, "Content-Type": "application/json"},
            data=json.dumps(
                {
                    "NotificationType": "ItemAdded",
                    "ItemId": "jf-42",
                    "ItemType": "Episode",
                    "ServerId": "jf-cloned-id",
                }
            ),
        )

        # Router refuses to route under collision. Same 202 path as
        # "no match found" since the user-visible outcome is the same:
        # use the per-server fallback URL or fix one server's identity.
        # Audit fix — also assert "ignored" body status. Without this, a
        # regression that silently picked the FIRST cloned server would
        # pass: 202 is also returned by the queued path. Distinguish.
        assert response.status_code == 202
        body = response.get_json() or {}
        assert body.get("status") == "ignored", (
            f"router silently picked a server despite identity collision — body={body!r}"
        )


class TestAuth:
    def test_missing_token_rejected(self, client):
        response = client.post(
            "/api/webhooks/incoming",
            headers={"Content-Type": "application/json"},
            data=json.dumps({"path": "/x.mkv"}),
        )
        # webhooks._authenticate_webhook returns 401 on missing token (never 403);
        # tightened from `in (401, 403)` so a regression that flips to a different
        # status (e.g. silent 200) can't slip through.
        assert response.status_code == 401, response.status_code
        body = response.get_json() or {}
        assert "Authentication required" in (body.get("error") or "")


class TestPayloadSizeLimit:
    """Webhook bodies cap at MAX_CONTENT_LENGTH (1 MiB) to thwart DoS."""

    def test_oversized_payload_returns_413(self, client, auth_headers):
        """Oversized payload returns 413 with a body identifying the cause.

        Audit fix — was status-code-only. A regression that custom-handled
        this and returned 413 with a misleading body could miss the format
        contract. Pin a body anchor so a regression that returned 413 with
        an empty/wrong body fails. Flask's default 413 page returns HTML
        containing 'Request Entity Too Large' and 'exceeds the capacity'.
        """
        # 2 MiB JSON blob — well over the 1 MiB cap.
        oversized = json.dumps({"path": "/x.mkv", "junk": "A" * (2 * 1024 * 1024)})
        response = client.post(
            "/api/webhooks/incoming",
            headers={**auth_headers, "Content-Type": "application/json"},
            data=oversized,
        )
        assert response.status_code == 413, response.status_code
        body_text = response.get_data(as_text=True).lower()
        # Pin canonical phrases from the Werkzeug default RequestEntityTooLarge
        # page. A regression that swapped to a custom 413 must still surface
        # at least one of these.
        assert "request entity too large" in body_text or "exceeds the capacity" in body_text or "413" in body_text, (
            f"413 body did not identify the size-limit cause: {body_text[:300]!r}"
        )

    def test_normal_size_payload_is_accepted(self, client, auth_headers):
        """Sanity: a small (real-world-sized) payload still gets through.

        Every webhook now lands as a Job — even ones for paths no server
        currently owns. That's deliberate (the orchestrator handles the
        no-owners outcome and writes a visible row to the Jobs UI rather
        than the router silently 202'ing). Mock the job-creation entry
        point so this test asserts the routing decision (status=queued)
        without spinning up a real worker thread.

        Tightened from `in (200, 202)` so a regression that returns the
        wrong code is caught immediately.
        """
        normal = json.dumps({"path": "/data/movies/Test/Test.mkv"})
        with patch(
            "media_preview_generator.web.webhook_router.create_vendor_webhook_job",
            return_value="job-fake-12345678",
        ):
            response = client.post(
                "/api/webhooks/incoming",
                headers={**auth_headers, "Content-Type": "application/json"},
                data=normal,
            )
        assert response.status_code == 202, response.status_code
        body = response.get_json() or {}
        assert body.get("status") == "queued", body


class TestDisabledServerWebhooks:
    """Matrix coverage for the production-bug shape called out in
    .claude/rules/testing.md ('cover the matrix, not one cell'):
    every webhook entry point must reject disabled servers.

    Pre-fix bug: ``_match_registry_server`` and ``webhook_per_server``
    looked up servers by vendor type only, ignoring ``cfg.enabled``.
    With a single configured Jellyfin/Emby server toggled off, the
    ``len(candidates) == 1`` short-circuit still returned it, the
    router ran ``parse_webhook`` + ``resolve_item_to_remote_path``,
    a job was created, and the disabled server received publishes
    — burning CPU on a server the user thought was paused.

    Each test asserts NO ``create_vendor_webhook_job`` call AND a
    202 response with the diagnostic reason in the body so users
    tailing logs / API responses can tell *why* nothing happened.
    """

    def test_jellyfin_webhook_ignored_when_server_disabled(self, client, auth_headers):
        _seed_servers(
            [
                {
                    "id": "jelly-1",
                    "type": "jellyfin",
                    "name": "Jellyfin Off",
                    "enabled": False,
                    "url": "http://jellyfin:8096",
                    "auth": {"method": "api_key", "api_key": "k"},
                    "libraries": [{"id": "1", "name": "TV", "remote_paths": ["/data/tv"], "enabled": True}],
                }
            ]
        )

        with patch(
            "media_preview_generator.web.webhook_router.create_vendor_webhook_job",
            return_value="job-should-not-be-created",
        ) as proc:
            response = client.post(
                "/api/webhooks/incoming",
                headers={**auth_headers, "Content-Type": "application/json"},
                data=json.dumps(
                    {
                        "NotificationType": "ItemAdded",
                        "ItemId": "jf-1",
                        "ItemType": "Episode",
                        "ServerId": "jelly-1",
                    }
                ),
            )

        assert response.status_code == 202, response.get_data(as_text=True)
        body = response.get_json() or {}
        assert body.get("status") == "ignored", body
        # The reason has to make it clear *why* — users reading logs need to
        # tell "no match" (mis-config) apart from "playback event" (expected).
        assert "match jellyfin" in (body.get("reason") or ""), body
        assert proc.call_count == 0, "Disabled Jellyfin server must not receive a webhook job"

    def test_emby_webhook_ignored_when_server_disabled(self, client, auth_headers):
        _seed_servers(
            [
                {
                    "id": "emby-1",
                    "type": "emby",
                    "name": "Emby Off",
                    "enabled": False,
                    "url": "http://emby:8096",
                    "auth": {"method": "api_key", "api_key": "k"},
                    "libraries": [{"id": "1", "name": "Movies", "remote_paths": ["/em/movies"], "enabled": True}],
                }
            ]
        )

        with patch(
            "media_preview_generator.web.webhook_router.create_vendor_webhook_job",
            return_value="job-should-not-be-created",
        ) as proc:
            response = client.post(
                "/api/webhooks/incoming",
                headers={**auth_headers, "Content-Type": "application/json"},
                data=json.dumps(
                    {
                        "Event": "library.new",
                        "Item": {"Id": "em-42"},
                        "Server": {"Id": "emby-1"},
                    }
                ),
            )

        assert response.status_code == 202, response.get_data(as_text=True)
        body = response.get_json() or {}
        assert body.get("status") == "ignored", body
        assert "match emby" in (body.get("reason") or ""), body
        assert proc.call_count == 0, "Disabled Emby server must not receive a webhook job"

    def test_plex_webhook_ignored_when_server_disabled(self, client, auth_headers):
        """Vendor-uniform: same fix must apply to Plex too — proves the gating
        is shared, not Emby/Jellyfin-specific.
        """
        _seed_servers(
            [
                {
                    "id": "plex-1",
                    "type": "plex",
                    "name": "Plex Off",
                    "enabled": False,
                    "url": "http://plex:32400",
                    "auth": {"token": "tok"},
                    "libraries": [{"id": "1", "name": "Movies", "remote_paths": ["/data/movies"], "enabled": True}],
                }
            ]
        )

        plex_payload = {
            "event": "library.new",
            "Metadata": {"ratingKey": "557676", "title": "Foo", "type": "movie"},
        }
        with patch(
            "media_preview_generator.web.webhook_router.create_vendor_webhook_job",
            return_value="job-should-not-be-created",
        ) as proc:
            response = client.post(
                "/api/webhooks/incoming",
                headers=auth_headers,
                data={"payload": json.dumps(plex_payload)},
                content_type="multipart/form-data",
            )

        assert response.status_code == 202, response.get_data(as_text=True)
        body = response.get_json() or {}
        assert body.get("status") == "ignored", body
        assert "match plex" in (body.get("reason") or ""), body
        assert proc.call_count == 0, "Disabled Plex server must not receive a webhook job"

    @pytest.mark.parametrize(
        "vendor,server_id,seed,payload_body,is_multipart",
        [
            (
                "emby",
                "emby-1",
                {
                    "id": "emby-1",
                    "type": "emby",
                    "name": "Emby Off",
                    "enabled": False,
                    "url": "http://emby:8096",
                    "auth": {"method": "api_key", "api_key": "k"},
                    "libraries": [{"id": "1", "name": "Movies", "remote_paths": ["/em/movies"], "enabled": True}],
                },
                {"Event": "library.new", "Item": {"Id": "em-42"}, "Server": {"Id": "emby-1"}},
                False,
            ),
            (
                "jellyfin",
                "jelly-1",
                {
                    "id": "jelly-1",
                    "type": "jellyfin",
                    "name": "Jellyfin Off",
                    "enabled": False,
                    "url": "http://jelly:8096",
                    "auth": {"method": "api_key", "api_key": "k"},
                    "libraries": [{"id": "1", "name": "TV", "remote_paths": ["/data/tv"], "enabled": True}],
                },
                {"NotificationType": "ItemAdded", "ItemId": "jf-1", "ItemType": "Episode", "ServerId": "jelly-1"},
                False,
            ),
            (
                "plex",
                "plex-1",
                {
                    "id": "plex-1",
                    "type": "plex",
                    "name": "Plex Off",
                    "enabled": False,
                    "url": "http://plex:32400",
                    "auth": {"token": "tok"},
                    "libraries": [{"id": "1", "name": "Movies", "remote_paths": ["/data/movies"], "enabled": True}],
                },
                {"event": "library.new", "Metadata": {"ratingKey": "557676", "title": "Foo", "type": "movie"}},
                True,
            ),
        ],
        ids=["emby", "jellyfin", "plex"],
    )
    def test_per_server_url_rejects_disabled_server(
        self, client, auth_headers, vendor, server_id, seed, payload_body, is_multipart
    ):
        """Per-server fallback URL must honour the disable switch
        for every vendor — Plex / Emby / Jellyfin all share the same
        ``webhook_per_server`` route, so the gating must hold uniformly.

        Pre-fix this matrix had only the Emby cell. A future per-vendor
        special-case in ``webhook_per_server`` could regress only Plex
        or Jellyfin and the single-cell test wouldn't catch it — the
        D34-shape regression the testing rules call out.

        202 (not 404) — the server exists, it's just paused. 404 would
        imply the user mistyped the URL; 202 with reason='server is
        disabled' tells them exactly what to do.
        """
        _seed_servers([seed])

        with patch(
            "media_preview_generator.web.webhook_router.create_vendor_webhook_job",
            return_value="job-should-not-be-created",
        ) as proc:
            if is_multipart:
                response = client.post(
                    f"/api/webhooks/server/{server_id}",
                    headers=auth_headers,
                    data={"payload": json.dumps(payload_body)},
                    content_type="multipart/form-data",
                )
            else:
                response = client.post(
                    f"/api/webhooks/server/{server_id}",
                    headers={**auth_headers, "Content-Type": "application/json"},
                    data=json.dumps(payload_body),
                )

        assert response.status_code == 202, response.get_data(as_text=True)
        body = response.get_json() or {}
        assert body.get("status") == "ignored", body
        assert body.get("reason") == "server is disabled", body
        assert proc.call_count == 0, f"Per-server URL must not bypass the disable switch for {vendor}"


class TestMasterSwitchGatesRouter:
    """ "Enable webhook processing" is the master switch for every incoming webhook.

    The UI and docs call it that, and the Sonarr/Radarr/Plex/Custom receivers
    honour it; the router (Plex Direct, Emby, Jellyfin, the per-server URL)
    has to as well, before it spends a vendor API call resolving the item.
    """

    _EMBY = {
        "id": "emby-1",
        "type": "emby",
        "name": "Emby",
        "enabled": True,
        "url": "http://emby:8096",
        "auth": {},
        "libraries": [{"id": "1", "name": "TV", "remote_paths": ["/data/tv"], "enabled": True}],
    }
    _JELLYFIN = {
        "id": "jelly-1",
        "type": "jellyfin",
        "name": "Jellyfin",
        "enabled": True,
        "url": "http://jellyfin:8096",
        "auth": {"method": "api_key", "api_key": "k"},
        "libraries": [{"id": "1", "name": "TV", "remote_paths": ["/data/tv"], "enabled": True}],
    }

    @pytest.mark.parametrize(
        "url, payload",
        [
            ("/api/webhooks/incoming", {"path": "/data/tv/Show/S01E01.mkv"}),
            (
                "/api/webhooks/incoming",
                {"NotificationType": "ItemAdded", "ItemId": "jf-42", "ItemType": "Episode", "ServerId": "jelly-1"},
            ),
            ("/api/webhooks/server/emby-1", {"path": "/data/tv/Show/S01E01.mkv"}),
        ],
        ids=["incoming-path", "incoming-jellyfin", "per-server"],
    )
    def test_no_job_when_webhooks_disabled(self, client, auth_headers, monkeypatch, url, payload):
        _seed_servers([self._EMBY, self._JELLYFIN])
        get_settings_manager().set("webhook_enabled", False)
        from media_preview_generator.servers.jellyfin import JellyfinServer

        resolve_calls = []
        monkeypatch.setattr(
            JellyfinServer,
            "resolve_item_to_remote_paths",
            lambda self, item_id: resolve_calls.append(item_id) or [(item_id, "/data/tv/Show/S01E01.mkv")],
        )

        with patch(
            "media_preview_generator.web.webhook_router.create_vendor_webhook_job", return_value="job-must-not-exist"
        ) as proc:
            response = client.post(url, headers=auth_headers, json=payload)

        assert response.status_code == 202, response.get_data(as_text=True)
        body = response.get_json()
        assert body["status"] == "ignored"
        assert body["reason"] == "webhooks disabled"
        assert proc.call_count == 0
        assert resolve_calls == []

    def test_job_created_when_webhooks_enabled(self, client, auth_headers):
        _seed_servers([self._EMBY])
        get_settings_manager().set("webhook_enabled", True)

        with patch(
            "media_preview_generator.web.webhook_router.create_vendor_webhook_job", return_value="job-fake-12345678"
        ) as proc:
            response = client.post(
                "/api/webhooks/server/emby-1", headers=auth_headers, json={"path": "/data/tv/Show/S01E01.mkv"}
            )

        assert response.status_code == 202
        assert proc.call_args.kwargs["canonical_path"] == "/data/tv/Show/S01E01.mkv"
        assert proc.call_args.kwargs["server_id_filter"] == "emby-1"


_VENDOR_PAYLOADS = {
    "plex": {"event": "library.new", "Metadata": {"ratingKey": "42", "title": "Foo", "type": "movie"}},
    "emby": {"Event": "library.new", "Item": {"Id": "42"}, "Server": {"Id": "vendor-server-id"}},
    "jellyfin": {"NotificationType": "ItemAdded", "ItemId": "42", "ItemType": "Movie"},
}


def _vendor_server(vendor: str, server_id: str, local_prefix: str) -> dict:
    return {
        "id": server_id,
        "type": vendor,
        "name": server_id,
        "enabled": True,
        "url": f"http://{server_id}:8096",
        "auth": {"token": "tok"} if vendor == "plex" else {"method": "api_key", "api_key": "k"},
        "libraries": [{"id": "1", "name": "Movies", "remote_paths": ["/em/movies"], "enabled": True}],
        "path_mappings": [{"remote_prefix": "/em", "local_prefix": local_prefix}],
    }


def _post_vendor_payload(client, auth_headers, url: str, vendor: str):
    payload = _VENDOR_PAYLOADS[vendor]
    if vendor == "plex":
        return client.post(
            url, headers=auth_headers, data={"payload": json.dumps(payload)}, content_type="multipart/form-data"
        )
    return client.post(url, headers={**auth_headers, "Content-Type": "application/json"}, data=json.dumps(payload))


@pytest.fixture
def _resolve_every_vendor_item(monkeypatch):
    from media_preview_generator.servers.emby import EmbyServer
    from media_preview_generator.servers.jellyfin import JellyfinServer
    from media_preview_generator.servers.plex import PlexServer

    for server_class in (PlexServer, EmbyServer, JellyfinServer):
        monkeypatch.setattr(
            server_class, "resolve_item_to_remote_paths", lambda self, item_id: [(item_id, "/em/movies/Foo.mkv")]
        )


@pytest.mark.usefixtures("_resolve_every_vendor_item")
class TestPerServerUrlMatrix:
    """The per-server URL names our own server id: it must pick that server for every vendor, and refuse a payload
    from another vendor, whatever the vendor-reported identity says."""

    @pytest.mark.parametrize("vendor", ["plex", "emby", "jellyfin"])
    def test_picks_the_named_server_of_two_with_the_same_vendor(self, client, auth_headers, vendor):
        _seed_servers([_vendor_server(vendor, f"{vendor}-1", "/one"), _vendor_server(vendor, f"{vendor}-2", "/two")])

        with patch(
            "media_preview_generator.web.webhook_router.create_vendor_webhook_job", return_value="job-fake-12345678"
        ) as proc:
            response = _post_vendor_payload(client, auth_headers, f"/api/webhooks/server/{vendor}-2", vendor)

        assert response.status_code == 202, response.get_data(as_text=True)
        proc.assert_called_once()
        assert proc.call_args.kwargs["server_id_filter"] == f"{vendor}-2"
        assert proc.call_args.kwargs["canonical_path"] == "/two/movies/Foo.mkv"

    @pytest.mark.parametrize(
        ("payload_vendor", "url_vendor"),
        [(p, u) for p in ("plex", "emby", "jellyfin") for u in ("plex", "emby", "jellyfin") if p != u],
    )
    def test_ignores_a_payload_from_another_vendor(self, client, auth_headers, payload_vendor, url_vendor):
        _seed_servers([_vendor_server(url_vendor, "target", "/one")])

        with patch("media_preview_generator.web.webhook_router.create_vendor_webhook_job") as proc:
            response = _post_vendor_payload(client, auth_headers, "/api/webhooks/server/target", payload_vendor)

        assert response.status_code == 202, response.get_data(as_text=True)
        assert response.get_json()["status"] == "ignored"
        proc.assert_not_called()
