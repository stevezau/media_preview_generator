"""Saving, changing and probing a server through ``/api/servers``: what is kept, refused, sent and masked."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from media_preview_generator.servers import ConnectionResult, ServerRegistry
from media_preview_generator.servers.emby import EmbyServer
from media_preview_generator.servers.jellyfin import JellyfinServer
from media_preview_generator.servers.plex import PlexServer
from media_preview_generator.web import plex_webhook_registration
from media_preview_generator.web.settings_manager import get_settings_manager

SHARED_FLASK_APP = True

TYPES = ("plex", "emby", "jellyfin")


def _entry(server_type: str, **extra) -> dict:
    key = "token" if server_type == "plex" else "api_key"
    return {
        "id": "s1",
        "type": server_type,
        "name": "Home",
        "enabled": True,
        "url": "http://old-host:8096",
        "auth": {"method": key, key: "SECRET-STORED"},
        "server_identity": "old-id",
        **extra,
    }


def _seed(entry: dict) -> None:
    get_settings_manager().set("media_servers", [entry])


def _saved() -> dict:
    return get_settings_manager().get("media_servers")[0]


@pytest.fixture
def probe(monkeypatch):
    """The client built for a request: connects, and says it is ``new-id``."""
    live = MagicMock()
    live.test_connection.return_value = ConnectionResult(ok=True, server_id="new-id", message="ok")
    build = MagicMock(return_value=live)
    monkeypatch.setattr(ServerRegistry, "build_server", build)
    build.live = live
    return build


class TestSavedTokenOnlyGoesToItsAddress:
    @pytest.mark.parametrize("setup_complete", [False, True])
    @pytest.mark.parametrize("server_type", TYPES)
    @pytest.mark.parametrize(
        "body",
        [
            {"url": "http://attacker:8096"},
            {"url": "https://old-host:8096"},
            {"url": "http://old-host:9999"},
            {"url": "http://attacker:8096", "auth": {"token": "***REDACTED***", "api_key": "***REDACTED***"}},
        ],
    )
    def test_a_moved_url_without_a_secret_is_refused(
        self, client, auth_headers, probe, setup_complete, server_type, body
    ):
        _seed(_entry(server_type))
        get_settings_manager().set("setup_complete", setup_complete)

        response = client.patch("/api/servers/s1", headers=auth_headers, json=body)

        assert response.status_code == 400
        assert "enter its token or sign in again" in response.get_json()["error"]
        probe.assert_not_called()
        assert _saved()["url"] == "http://old-host:8096"

    def test_a_moved_url_with_a_new_secret_drops_the_old_ones(self, client, auth_headers, probe):
        _seed(_entry("jellyfin", auth={"method": "password", "access_token": "OLD", "user_id": "u"}))

        response = client.put(
            "/api/servers/s1",
            headers=auth_headers,
            json={"url": "http://new-host:8096", "auth": {"method": "api_key", "api_key": "NEW"}},
        )

        assert response.status_code == 200, response.get_json()
        assert _saved()["auth"] == {"method": "api_key", "api_key": "NEW", "user_id": "u"}
        sent = probe.call_args.args[0]
        assert (sent.url, sent.auth) == ("http://new-host:8096", _saved()["auth"])

    @pytest.mark.parametrize("url", ["http://old-host:8096/base", "http://OLD-HOST:8096"])
    def test_the_same_address_needs_no_secret(self, client, auth_headers, probe, url):
        _seed(_entry("emby"))

        response = client.put("/api/servers/s1", headers=auth_headers, json={"url": url})

        assert response.status_code == 200
        assert _saved()["auth"]["api_key"] == "SECRET-STORED"


class TestUpdateIdentity:
    def test_a_new_address_stores_the_probed_identity(self, client, auth_headers, probe):
        _seed(_entry("emby"))

        client.put("/api/servers/s1", headers=auth_headers, json={"url": "http://n:1", "auth": {"api_key": "k"}})

        assert _saved()["server_identity"] == "new-id"

    @pytest.mark.parametrize("body", [{"auth": {"api_key": "k2"}}, {"url": "http://old-host:8096/base"}])
    def test_a_failed_probe_drops_the_identity_read_with_the_old_connection(self, client, auth_headers, probe, body):
        _seed(_entry("emby"))
        probe.live.test_connection.side_effect = ConnectionError("down")

        response = client.put("/api/servers/s1", headers=auth_headers, json=body)

        assert response.status_code == 200
        assert not _saved()["server_identity"]

    def test_an_edit_of_something_else_keeps_the_identity(self, client, auth_headers, probe):
        _seed(_entry("emby"))

        client.put("/api/servers/s1", headers=auth_headers, json={"name": "Loft"})

        assert _saved()["server_identity"] == "old-id"

    @pytest.mark.parametrize(
        ("route", "server_type"),
        [("test-connection", "emby"), ("test-connection", "plex"), ("refresh-libraries", "plex")],
    )
    def test_a_server_reinstalled_at_the_same_address_is_picked_up(
        self, client, auth_headers, probe, route, server_type
    ):
        _seed(_entry(server_type))
        probe.live.list_libraries.return_value = []

        response = client.post(f"/api/servers/s1/{route}", headers=auth_headers)

        assert response.status_code == 200, response.get_json()
        assert _saved()["server_identity"] == "new-id"

    @pytest.mark.parametrize("route", ["test-connection", "refresh-libraries"])
    def test_a_probe_of_a_connection_changed_meanwhile_is_not_kept(self, client, auth_headers, probe, route):
        _seed(_entry("emby"))
        probe.live.list_libraries.return_value = []

        def move_elsewhere():
            _seed({**_saved(), "url": "http://elsewhere:1", "server_identity": None})
            return ConnectionResult(ok=True, server_id="new-id", message="ok")

        probe.live.test_connection.side_effect = move_elsewhere

        client.post(f"/api/servers/s1/{route}", headers=auth_headers)

        assert not _saved()["server_identity"]

    def test_an_edit_made_during_the_probe_is_kept(self, client, auth_headers, probe):
        _seed(_entry("emby"))

        def rename_elsewhere():
            _seed({**_saved(), "name": "Renamed elsewhere"})
            return ConnectionResult(ok=True, server_id="new-id", message="ok")

        probe.live.test_connection.side_effect = rename_elsewhere

        client.put("/api/servers/s1", headers=auth_headers, json={"auth": {"api_key": "k2"}})

        assert (_saved()["name"], _saved()["auth"]["api_key"]) == ("Renamed elsewhere", "k2")


class TestDeleteAndSwitch:
    @pytest.mark.parametrize("fails", [False, True])
    def test_deleting_a_plex_server_unregisters_its_webhook(self, client, auth_headers, monkeypatch, fails):
        _seed(_entry("plex", output={"webhook_public_url": "http://app/hook"}))
        unregister = MagicMock(side_effect=RuntimeError("plex.tv down") if fails else None)
        monkeypatch.setattr(plex_webhook_registration, "unregister", unregister)

        response = client.delete("/api/servers/s1", headers=auth_headers)

        assert response.status_code == 200
        unregister.assert_called_once_with("SECRET-STORED", "http://app/hook", keep=[])
        assert get_settings_manager().get("media_servers") == []

    @pytest.mark.parametrize("enabled", [True, False])
    def test_the_switch_is_saved(self, client, auth_headers, enabled):
        _seed(_entry("emby", enabled=not enabled))

        response = client.patch("/api/servers/s1/enabled", headers=auth_headers, json={"enabled": enabled})

        assert response.status_code == 200
        assert _saved()["enabled"] is enabled

    def test_the_switch_refuses_text(self, client, auth_headers):
        _seed(_entry("emby"))

        response = client.patch("/api/servers/s1/enabled", headers=auth_headers, json={"enabled": "false"})

        assert response.status_code == 400
        assert _saved()["enabled"] is True


class TestSaveValues:
    def test_output_keys_the_caller_leaves_out_are_kept(self, client, auth_headers, tmp_path):
        _seed(_entry("plex", output={"webhook_public_url": "http://app/hook", "width": 320}))

        response = client.put(
            "/api/servers/s1", headers=auth_headers, json={"output": {"plex_config_folder": str(tmp_path)}}
        )

        assert response.status_code == 200, response.get_json()
        assert _saved()["output"] == {
            "webhook_public_url": "http://app/hook",
            "width": 320,
            "plex_config_folder": str(tmp_path),
        }

    @pytest.mark.parametrize("server_type", TYPES)
    @pytest.mark.parametrize(
        "output",
        ["abc", [1], {"width": "wide"}, {"width": 0}] + [{"save_with_media": "false"}],
    )
    def test_output_of_the_wrong_type_is_refused(self, client, auth_headers, server_type, output):
        _seed(_entry(server_type, output={"width": 320}))

        response = client.put("/api/servers/s1", headers=auth_headers, json={"output": output})

        assert response.status_code == 400
        assert response.get_json()["error"].startswith("output")
        assert _saved()["output"] == {"width": 320}

    def test_a_bad_value_already_saved_does_not_block_a_save(self, client, auth_headers):
        _seed(_entry("emby", output={"width": "wide"}))

        response = client.put("/api/servers/s1", headers=auth_headers, json={"name": "N", "output": {"width": "wide"}})

        assert response.status_code == 200, response.get_json()

    def test_a_saved_frame_interval_is_dropped_by_the_next_save(self, client, auth_headers):
        """Older versions stored one per server; nothing reads it, so a save doesn't carry it on."""
        _seed(_entry("emby", output={"width": 320, "frame_interval": 5}))

    def test_interval_defaults_to_ten_when_no_global_one_is_saved(self, client, auth_headers, probe):
        get_settings_manager().apply_changes(deletes=["thumbnail_interval"])

        response = client.put("/api/servers/s1", headers=auth_headers, json={"name": "N"})

        assert response.status_code == 200, response.get_json()
        assert _saved()["output"] == {"width": 320}

    @pytest.mark.parametrize(
        "body",
        [{"enabled": "false"}, {"enabled": None}, {"verify_ssl": "false"}, {"verify_ssl": None}]
        + [{"timeout": -5}, {"timeout": 0}, {"timeout": True}],
    )
    def test_bad_connection_flags_are_refused(self, client, auth_headers, body):
        _seed(_entry("emby", timeout=30, verify_ssl=True))

        response = client.put("/api/servers/s1", headers=auth_headers, json=body)

        assert response.status_code == 400
        assert (_saved()["enabled"], _saved()["verify_ssl"], _saved()["timeout"]) == (True, True, 30)

    def test_a_certificate_check_saved_as_text_stays_off_through_an_edit(self, client, auth_headers):
        _seed(_entry("emby", verify_ssl="false"))

        response = client.put("/api/servers/s1", headers=auth_headers, json={"name": "New"})

        assert response.status_code == 200, response.get_json()
        assert _saved()["verify_ssl"] is False

    def test_fix_all_refuses_install_plugin_text(self, client, auth_headers, probe):
        _seed(_entry("jellyfin"))

        response = client.post(
            "/api/servers/s1/trickplay-fix-all", headers=auth_headers, json={"install_plugin": "false"}
        )

        assert response.status_code == 400
        probe.live.trickplay_fix_all.assert_not_called()


class TestMissingFolders:
    MAPPING = [{"remote_prefix": "/media", "local_prefix": "/not/mounted/now"}]

    @pytest.mark.parametrize("body", [{"name": "New"}, {"name": "New", "path_mappings": MAPPING, "exclude_paths": []}])
    def test_a_saved_mapping_that_is_missing_does_not_block_an_edit(self, client, auth_headers, body):
        _seed(_entry("emby", path_mappings=self.MAPPING))

        response = client.put("/api/servers/s1", headers=auth_headers, json=body)

        assert response.status_code == 200, response.get_json()
        assert _saved()["name"] == "New"

    def test_a_saved_plex_config_folder_that_is_missing_does_not_block_an_edit(self, client, auth_headers):
        output = {"plex_config_folder": "/not/mounted/now", "frame_interval": 10}
        _seed(_entry("plex", output=output))

        response = client.put("/api/servers/s1", headers=auth_headers, json={"name": "New", "output": output})

        assert response.status_code == 200, response.get_json()

    def test_a_new_missing_folder_is_refused(self, client, auth_headers):
        _seed(_entry("emby", path_mappings=self.MAPPING))
        changed = [{"remote_prefix": "/media", "local_prefix": "/also/missing"}]

        response = client.put("/api/servers/s1", headers=auth_headers, json={"path_mappings": changed})

        assert response.status_code == 400


class TestRefreshSaysWhatArrivedOff:
    @pytest.mark.parametrize(("server_type", "expected_off"), [("plex", ["2"]), ("emby", []), ("jellyfin", [])])
    def test_new_libraries_off(self, client, auth_headers, monkeypatch, server_type, expected_off):
        _seed(_entry(server_type, libraries=[{"id": "1", "name": "Movies", "remote_paths": [], "enabled": True}]))
        sections = [MagicMock(key=key, title=f"L{key}", METADATA_TYPE="movie", locations=[]) for key in (1, 2)]
        folders = [{"ItemId": key, "Name": f"L{key}", "CollectionType": "movies", "Locations": []} for key in "12"]

        def answer(*_args, **_kwargs):
            response = MagicMock()
            response.library.sections.return_value = sections
            response.json.return_value = folders
            return response

        monkeypatch.setattr(PlexServer, "connect", answer)
        for cls in (EmbyServer, JellyfinServer):
            monkeypatch.setattr(cls, "_request", answer)

        response = client.post("/api/servers/s1/refresh-libraries", headers=auth_headers)

        assert response.status_code == 200, response.get_json()
        assert response.get_json()["new_libraries_off"] == expected_off


LEAK = "GET http://host/x?X-Plex-Token=SECRET-LEAK failed"


class TestSecretsAreMasked:
    @pytest.mark.parametrize(
        ("server_type", "method", "url", "call"),
        [
            ("emby", "post", "test-connection", "test_connection"),
            ("emby", "get", "health-check", "check_settings_health"),
            ("emby", "get", "previews-readiness", "previews_readiness"),
            ("emby", "get", "vendor-extraction/status", "get_vendor_extraction_status"),
            ("jellyfin", "post", "install-plugin", "install_plugin"),
            ("jellyfin", "post", "uninstall-plugin", "uninstall_plugin"),
            ("jellyfin", "post", "trickplay-fix-all", "trickplay_fix_all"),
            ("jellyfin", "post", "trickplay-options", "sync_trickplay_options"),
            ("emby", "post", "refresh-libraries", "list_libraries"),
        ],
    )
    def test_an_error_from_the_client(self, client, auth_headers, probe, server_type, method, url, call):
        _seed(_entry(server_type))
        getattr(probe.live, call).side_effect = RuntimeError(LEAK)

        response = getattr(client, method)(f"/api/servers/s1/{url}", headers=auth_headers)

        text = response.get_data(as_text=True)
        assert "SECRET-LEAK" not in text
        assert "X-Plex-Token=****" in text

    def test_an_error_the_client_returns(self, client, auth_headers, probe):
        _seed(_entry("jellyfin"))
        probe.live.install_plugin.return_value = {"ok": False, "steps": [{"detail": LEAK}], "error": LEAK}

        response = client.post("/api/servers/s1/install-plugin", headers=auth_headers)

        assert "SECRET-LEAK" not in response.get_data(as_text=True)
        assert response.get_json()["error"].endswith("X-Plex-Token=**** failed")

    def test_the_dashboard_probe(self, client, auth_headers, probe):
        _seed(_entry("emby"))
        probe.live.test_connection.return_value = ConnectionResult(ok=False, message=LEAK)

        from media_preview_generator.web.routes.api_system import _probe_media_server_entry

        assert "SECRET-LEAK" not in _probe_media_server_entry(_saved())["error"]


class TestReadinessCrash:
    def test_a_check_that_raises_is_not_an_empty_success(self, client, auth_headers, probe):
        _seed(_entry("emby"))
        probe.live.previews_readiness.side_effect = RuntimeError("boom")

        response = client.get("/api/servers/s1/previews-readiness", headers=auth_headers)

        assert response.status_code == 502
        assert response.get_json() == {"ok": False, "error": "boom"}


class TestPlexOnlyRoutes:
    @pytest.mark.parametrize(
        ("url", "body", "message"),
        [
            ("plex-loudness-analysis", {}, "Loudness analysis only applies to Plex."),
            ("plex-loudness-library-analysis", {"library_ids": ["1"]}, "Loudness analysis only applies to Plex."),
            ("plex-voice-activity", {}, "Voice activity only applies to Plex."),
            ("plex-voice-library-activity", {"library_ids": ["1"]}, "Voice activity only applies to Plex."),
            ("plex-scheduled-jobs", {}, "Scheduled jobs only apply to Plex."),
        ],
    )
    def test_the_refusal_names_the_feature_asked_about(self, client, auth_headers, url, body, message):
        _seed(_entry("emby"))

        response = client.post(f"/api/servers/s1/{url}", headers=auth_headers, json=body)

        assert response.status_code == 400
        assert response.get_json()["error"] == f"This server isn't Plex. {message}"


class TestJellyfinOutputStatus:
    ITEM = "0123456789abcdef0123456789abcdef"
    DASHED = "01234567-89ab-cdef-0123-456789abcdef"

    def _ask(self, client, auth_headers, output: dict, **query) -> dict:
        _seed(_entry("jellyfin", output={"width": 320, **output}))
        response = client.get("/api/servers/s1/output-status", headers=auth_headers, query_string=query)
        assert response.status_code == 200, response.get_json()
        return response.get_json()

    @pytest.mark.parametrize("present", [True, False])
    def test_beside_the_video_the_first_sheet_answers(self, client, auth_headers, tmp_path, present):
        sheet = tmp_path / "Film.trickplay" / "320 - 10x10" / "0.jpg"
        if present:
            sheet.parent.mkdir(parents=True)
            sheet.write_bytes(b"\xff\xd8\xff")

        status = self._ask(client, auth_headers, {}, path=str(tmp_path / "Film.mkv"))

        assert status["paths"] == [str(sheet)]
        assert status["exists"] is present
        assert status["missing_paths"] == ([] if present else [str(sheet)])

    def test_off_media_without_an_item_id_asks_for_one(self, client, auth_headers, tmp_path):
        output = {"save_with_media": False, "jellyfin_config_folder": str(tmp_path)}

        status = self._ask(client, auth_headers, output, path="/m/Film.mkv")

        assert status["needs_item_id"] is True

    @pytest.mark.parametrize("item_id", [ITEM, DASHED])
    def test_off_media_with_an_item_id_gives_its_folder(self, client, auth_headers, tmp_path, item_id):
        output = {"save_with_media": False, "jellyfin_config_folder": str(tmp_path)}

        status = self._ask(client, auth_headers, output, path="/m/Film.mkv", item_id=item_id)

        assert status["paths"] == [str(tmp_path / "data/trickplay/01" / self.DASHED / "320 - 10x10" / "0.jpg")]

    def test_off_media_is_under_the_trickplay_folder_the_server_reports(
        self, client, auth_headers, tmp_path, monkeypatch
    ):
        live = MagicMock(offmedia_trickplay_root="moved/trickplay")
        monkeypatch.setattr(ServerRegistry, "build_server", staticmethod(lambda _cfg: live))
        output = {"save_with_media": False, "jellyfin_config_folder": str(tmp_path)}

        status = self._ask(client, auth_headers, output, path="/m/Film.mkv", item_id=self.ITEM)

        assert status["paths"] == [str(tmp_path / "moved/trickplay/01" / self.DASHED / "320 - 10x10" / "0.jpg")]

    def test_off_media_without_a_config_folder_does_not_ask_for_an_id(self, client, auth_headers):
        status = self._ask(client, auth_headers, {"save_with_media": False}, path="/m/Film.mkv", item_id=self.ITEM)

        assert status["needs_item_id"] is False
        assert "jellyfin_config_folder" in status["message"]
