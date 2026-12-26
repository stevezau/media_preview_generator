"""The settings and setup APIs, their value bounds and the config folder checks."""

# ruff: noqa: F811 - imported fixtures

import os
from unittest.mock import patch

import pytest

from tests.helpers.routes_app import (
    _api_headers,
    client,  # noqa: F401 - fixtures
)
from tests.helpers.skips import posix_not_root

SHARED_FLASK_APP = True


MODULE_APP_ENV = {"CONFIG_DIR": "{config_dir}", "WEB_AUTH_TOKEN": "test-token-12345678", "WEB_PORT": "8099"}


MODULE_APP_SETTINGS = {"setup_complete": True}


MODULE_APP_AUTH_TOKEN = "test-token-12345678"


# The api blueprint is exempt from CSRF; tests of the forms turn it on themselves.
MODULE_APP_CONFIG = {"WTF_CSRF_ENABLED": False}


@pytest.fixture()
def plex_root(tmp_path, monkeypatch):
    """``tmp_path`` as the root a Plex config folder must be inside."""
    monkeypatch.setattr("media_preview_generator.web.routes.api_settings.PLEX_DATA_ROOT", str(tmp_path))
    return tmp_path


# ---------------------------------------------------------------------------
# Settings API
# ---------------------------------------------------------------------------


class TestSettingsAPI:
    """Test /api/settings endpoints."""

    def test_get_settings(self, client):
        resp = client.get("/api/settings", headers=_api_headers())
        assert resp.status_code == 200
        data = resp.get_json()
        # Pin the types that downstream UI math/widgets bind to —
        # bare key-presence let a regression returning None / "" pass.
        assert isinstance(data["gpu_threads"], int)
        assert isinstance(data["cpu_threads"], int)
        assert data["plex_verify_ssl"] is True

    def test_removed_max_concurrent_jobs_is_not_served_and_a_post_with_it_is_ignored(self, client):
        """The setting is gone: GET omits it, and an old client that still posts it is not refused or stored."""
        assert "max_concurrent_jobs" not in client.get("/api/settings", headers=_api_headers()).get_json()

        resp = client.post(
            "/api/settings",
            headers=_api_headers(),
            json={"max_concurrent_jobs": 99, "cpu_threads": 1},
        )

        assert resp.status_code == 200
        from media_preview_generator.web.settings_manager import get_settings_manager

        assert get_settings_manager().get("max_concurrent_jobs") is None
        assert "max_concurrent_jobs" not in client.get("/api/settings", headers=_api_headers()).get_json()

    def test_get_settings_returns_path_mappings(self, client):
        """GET /api/settings includes path_mappings when present."""
        path_mappings = [
            {
                "plex_prefix": "/data",
                "local_prefix": "/mnt/data",
                "webhook_prefixes": [],
            }
        ]
        client.post(
            "/api/settings",
            headers=_api_headers(),
            json={"path_mappings": path_mappings},
        )
        resp = client.get("/api/settings", headers=_api_headers())
        assert resp.status_code == 200
        assert resp.get_json().get("path_mappings") == path_mappings

    def test_get_settings_returns_exclude_paths(self, client):
        """GET /api/settings includes exclude_paths; save and load round-trip."""
        exclude_paths = [
            {"value": "/mnt/media/archive", "type": "path"},
            {"value": r".*\.iso$", "type": "regex"},
        ]
        client.post(
            "/api/settings",
            headers=_api_headers(),
            json={"exclude_paths": exclude_paths},
        )
        resp = client.get("/api/settings", headers=_api_headers())
        assert resp.status_code == 200
        assert resp.get_json().get("exclude_paths") == exclude_paths

    def test_save_settings_writes_plex_fields_into_media_servers(self, client):
        """Per-server Plex fields go into media_servers[0], not legacy keys.

        The Settings POST and Setup Wizard route plex_url /
        plex_token / plex_verify_ssl / plex_config_folder /
        selected_libraries / path_mappings / exclude_paths into the first
        Plex entry of ``media_servers``. The flat top-level keys should
        NOT be persisted alongside (avoids dual state).
        """
        from media_preview_generator.web.settings_manager import get_settings_manager

        client.post(
            "/api/settings",
            headers=_api_headers(),
            json={
                "plex_url": "http://plex.example:32400",
                "plex_token": "secret-token-123",
                "plex_verify_ssl": False,
                "plex_config_folder": "/srv/plex_data",
                "selected_libraries": ["1", "2"],
                "path_mappings": [{"plex_prefix": "/plex_data", "local_prefix": "/mnt/data", "webhook_prefixes": []}],
            },
        )

        sm = get_settings_manager()
        servers = sm.get("media_servers") or []
        assert len(servers) == 1
        plex = servers[0]
        assert plex["type"] == "plex"
        assert plex["url"] == "http://plex.example:32400"
        assert plex["auth"]["token"] == "secret-token-123"
        assert plex["verify_ssl"] is False
        assert plex["output"]["plex_config_folder"] == "/srv/plex_data"
        assert {lib["id"] for lib in plex["libraries"] if lib.get("enabled")} == {"1", "2"}
        assert plex["path_mappings"] == [
            {"plex_prefix": "/plex_data", "local_prefix": "/mnt/data", "webhook_prefixes": []}
        ]
        # Per-server fields must NOT be written as legacy top-level keys —
        # otherwise we'd have dual state and migrations get confused.
        raw = sm.get_all()
        assert "plex_url" not in raw
        assert "plex_token" not in raw
        assert "plex_config_folder" not in raw
        assert "selected_libraries" not in raw
        assert "path_mappings" not in raw

    def test_the_wizards_library_picks_are_saved_with_their_name_and_kind(self, client):
        """A Photo library ticked there stays on once its folders are read (``Library.enabled_as``)."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        picks = [
            {"id": 1, "name": "Films", "type": "movie"},
            {"id": "2", "name": "Shows", "type": "show"},
            {"id": "5", "name": "Phone", "type": "photo"},
        ]
        plex = {"plex_url": "http://plex.example:32400", "plex_token": "secret-token-123"}
        response = client.post("/api/settings", headers=_api_headers(), json={**plex, "selected_libraries": picks})

        assert response.status_code == 200
        (server,) = get_settings_manager().get("media_servers")
        assert sorted(server["libraries"], key=lambda lib: lib["id"]) == [
            {"id": "1", "name": "Films", "remote_paths": [], "enabled": True, "kind": "movie"},
            {"id": "2", "name": "Shows", "remote_paths": [], "enabled": True, "kind": "episode"},
            {"id": "5", "name": "Phone", "remote_paths": [], "enabled": True, "kind": "photo"},
        ]
        assert sorted(client.get("/api/settings", headers=_api_headers()).get_json()["selected_libraries"]) == [
            "1",
            "2",
            "5",
        ]

        # Going back and picking others switches the saved ones and adds the new one.
        again = [picks[0], {"id": "7", "name": "Drone", "type": "photo"}]
        client.post("/api/settings", headers=_api_headers(), json={"selected_libraries": again})

        (server,) = get_settings_manager().get("media_servers")
        saved = {lib["id"]: (lib["name"], lib["kind"], lib["enabled"]) for lib in server["libraries"]}
        assert saved == {
            "1": ("Films", "movie", True),
            "2": ("Shows", "episode", False),
            "5": ("Phone", "photo", False),
            "7": ("Drone", "photo", True),
        }

    def test_picking_a_library_saved_without_its_kind_adds_the_kind(self, client):
        from media_preview_generator.web.settings_manager import get_settings_manager

        plex = {"plex_url": "http://plex.example:32400", "plex_token": "secret-token-123"}
        client.post("/api/settings", headers=_api_headers(), json={**plex, "selected_libraries": ["5"]})
        pick = {"id": "5", "name": "Phone", "type": "photo"}
        client.post("/api/settings", headers=_api_headers(), json={"selected_libraries": [pick]})

        (server,) = get_settings_manager().get("media_servers")
        assert [(lib["id"], lib["kind"], lib["enabled"]) for lib in server["libraries"]] == [("5", "photo", True)]

    def test_save_settings_preserves_existing_token_when_redacted(self, client):
        """POSTing token='****' (the placeholder GET returns) keeps the existing token."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        # Set an initial token
        client.post(
            "/api/settings",
            headers=_api_headers(),
            json={"plex_url": "http://plex:32400", "plex_token": "real-token"},
        )
        # Re-save with the placeholder — token should NOT be wiped
        client.post(
            "/api/settings",
            headers=_api_headers(),
            json={"plex_token": "****", "plex_verify_ssl": True},
        )
        sm = get_settings_manager()
        plex = (sm.get("media_servers") or [{}])[0]
        assert plex["auth"]["token"] == "real-token"

    @pytest.mark.parametrize(
        ("body", "kept"),
        [
            ({"plex_url": "http://other-plex:32400", "plex_token": "real-token"}, False),
            ({"plex_token": "another-token"}, False),
            ({"plex_url": "http://plex:32400", "plex_token": "real-token"}, True),
            ({"plex_url": "http://plex:32400", "plex_token": "****", "plex_verify_ssl": False}, True),
        ],
    )
    def test_the_saved_identity_goes_with_the_address_and_token_it_was_read_with(self, client, body, kept):
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        client.post(
            "/api/settings",
            headers=_api_headers(),
            json={"plex_url": "http://plex:32400", "plex_token": "real-token"},
        )
        sm.set("media_servers", [{**sm.get("media_servers")[0], "server_identity": "old-id"}])

        response = client.post("/api/settings", headers=_api_headers(), json=body)

        assert response.status_code == 200, response.get_json()
        assert sm.get("media_servers")[0].get("server_identity") == ("old-id" if kept else None)

    @pytest.mark.parametrize("token", [{}, {"plex_token": "****"}, {"plex_token": ""}])
    @pytest.mark.parametrize("url", ["http://attacker:32400", "https://plex:32400", "http://plex:9999"])
    def test_a_new_plex_address_needs_the_token_again(self, client, url, token):
        from media_preview_generator.web.settings_manager import get_settings_manager

        client.post(
            "/api/settings", headers=_api_headers(), json={"plex_url": "http://plex:32400", "plex_token": "real-token"}
        )

        response = client.post("/api/settings", headers=_api_headers(), json={"plex_url": url, **token})

        assert response.status_code == 400
        assert "enter its token or sign in again" in response.get_json()["error"]
        (plex,) = get_settings_manager().get("media_servers")
        assert (plex["url"], plex["auth"]["token"]) == ("http://plex:32400", "real-token")

    def test_save_settings_preserves_webhook_secret_when_redacted(self, client):
        """POSTing webhook_secret='****' (the placeholder GET returns) must not poison the secret.

        Without this guard, a UI that reads settings and re-saves them
        wholesale would silently overwrite the actual secret with the
        masked sentinel — turning '****' into a valid auth token.
        """
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        sm.set("webhook_secret", "real-secret-xyz")

        # POST '****' (what GET returns when secret is set)
        resp = client.post(
            "/api/settings",
            headers=_api_headers(),
            json={"webhook_secret": "****"},
        )
        assert resp.status_code == 200
        assert sm.get("webhook_secret") == "real-secret-xyz"

        # POST empty string also a no-op
        resp = client.post(
            "/api/settings",
            headers=_api_headers(),
            json={"webhook_secret": ""},
        )
        assert resp.status_code == 200
        assert sm.get("webhook_secret") == "real-secret-xyz"

        # POST a real new value still rotates
        resp = client.post(
            "/api/settings",
            headers=_api_headers(),
            json={"webhook_secret": "rotated-secret"},
        )
        assert resp.status_code == 200
        assert sm.get("webhook_secret") == "rotated-secret"

    def test_save_settings_removes_webhook_secret_when_null(self, client):
        """``null`` is the only way to remove a secret: senders then use the access token."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        sm.set("webhook_secret", "real-secret-xyz")

        with patch(
            "media_preview_generator.web.plex_webhook_registration.reregister_plex_webhooks_after_secret_rotation",
            return_value=[],
        ) as reregister:
            resp = client.post("/api/settings", headers=_api_headers(), json={"webhook_secret": None})

        assert resp.status_code == 200
        assert not sm.get("webhook_secret")
        reregister.assert_called_once()

    def test_get_settings_shows_the_backup_limits_in_force(self, client, monkeypatch):
        """With nothing saved, the environment's limits apply; showing the defaults would save them over these."""
        monkeypatch.setenv("CONFIG_BACKUP_KEEP", "50")
        monkeypatch.setenv("CONFIG_BACKUP_MAX_AGE_DAYS", "30")

        data = client.get("/api/settings", headers=_api_headers()).get_json()

        assert (data["config_backup_keep"], data["config_backup_max_age_days"]) == (50, 30)

    def test_get_settings_projects_from_media_servers(self, client):
        """GET /api/settings returns plex_url derived from media_servers[0]."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        sm.update(
            {
                "media_servers": [
                    {
                        "id": "plex-default",
                        "type": "plex",
                        "name": "Plex",
                        "enabled": True,
                        "url": "http://from-media-servers:32400",
                        "auth": {"token": "abc"},
                        "verify_ssl": False,
                        "libraries": [{"id": "5", "name": "Movies", "enabled": True}],
                        "path_mappings": [],
                        "exclude_paths": [],
                        "output": {"plex_config_folder": "/x"},
                    }
                ],
            }
        )
        resp = client.get("/api/settings", headers=_api_headers())
        data = resp.get_json()
        assert data["plex_url"] == "http://from-media-servers:32400"
        assert data["plex_token"] == "****"
        assert data["plex_verify_ssl"] is False
        assert data["plex_config_folder"] == "/x"
        assert data["selected_libraries"] == ["5"]

    def test_get_settings_never_leaks_real_credentials_anywhere_in_response(self, client):
        """No stored secret may appear anywhere in the response, including a field added later."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        secrets = {
            "plex token": "SECRET-PLEX-TOKEN-DO-NOT-LEAK",
            "emby API key": "SECRET-EMBY-KEY-DO-NOT-LEAK",
            "jellyfin password": "SECRET-JELLYFIN-PASSWORD-DO-NOT-LEAK",
            "jellyfin access token": "SECRET-JELLYFIN-TOKEN-DO-NOT-LEAK",
            "TheIntroDB key": "SECRET-INTRODB-KEY-DO-NOT-LEAK",
            "webhook secret": "SECRET-WEBHOOK-DO-NOT-LEAK",
        }

        def server(server_id, auth):
            return {
                "id": server_id,
                "type": server_id,
                "name": server_id,
                "enabled": True,
                "url": "http://x:1",
                "auth": auth,
            }

        get_settings_manager().update(
            {
                "media_servers": [
                    server("plex", {"token": secrets["plex token"]}),
                    server("emby", {"method": "api_key", "api_key": secrets["emby API key"]}),
                    server(
                        "jellyfin",
                        {
                            "method": "password",
                            "password": secrets["jellyfin password"],
                            "access_token": secrets["jellyfin access token"],
                        },
                    ),
                ],
                "markers": {"sources": [{"id": "theintrodb", "enabled": True, "api_key": secrets["TheIntroDB key"]}]},
                "webhook_secret": secrets["webhook secret"],
            }
        )

        resp = client.get("/api/settings", headers=_api_headers())

        assert resp.status_code == 200
        leaked = [label for label, secret in secrets.items() if secret.encode() in resp.data]
        assert not leaked, f"GET /api/settings leaked: {leaked}"

    def test_save_settings(self, client):
        # Pre-seed gpu_config so gpu_threads setter can distribute workers
        client.post(
            "/api/settings",
            headers=_api_headers(),
            json={
                "gpu_config": [
                    {
                        "device": "/dev/gpu0",
                        "name": "GPU 0",
                        "type": "vaapi",
                        "enabled": True,
                        "workers": 1,
                        "ffmpeg_threads": 2,
                    },
                ]
            },
        )
        resp = client.post(
            "/api/settings",
            headers=_api_headers(),
            json={
                "gpu_threads": 2,
                "cpu_threads": 4,
                "plex_verify_ssl": False,
            },
        )
        assert resp.status_code == 200
        assert resp.get_json()["success"] is True

        # Verify setting persisted
        resp2 = client.get("/api/settings", headers=_api_headers())
        data = resp2.get_json()
        assert data["gpu_threads"] == 2
        assert data["cpu_threads"] == 4
        assert data["plex_verify_ssl"] is False

    def test_save_settings_ignores_unknown_fields(self, client):
        # An unknown field is dropped, not saved into settings.json.
        resp = client.post(
            "/api/settings",
            headers=_api_headers(),
            json={
                "unknown_field": "ignored",
                "plex_verify_ssl": False,
            },
        )
        assert resp.status_code == 200

        # GET back and assert the unknown field never lands in the response.
        get_resp = client.get("/api/settings", headers=_api_headers())
        assert get_resp.status_code == 200
        body = get_resp.get_json()
        assert "unknown_field" not in body, f"unknown field leaked into settings: {body!r}"
        # Sanity: the legitimate fields DID persist.
        assert body["plex_verify_ssl"] is False

    def test_save_settings_warns_zero_cpu_and_zero_gpu(self, client):
        """Saving with both CPU and GPU workers at zero succeeds with a warning."""
        resp = client.post(
            "/api/settings",
            headers=_api_headers(),
            json={
                "cpu_threads": 0,
                "gpu_config": [
                    {
                        "device": "/dev/dri/renderD128",
                        "name": "Test GPU",
                        "type": "vaapi",
                        "enabled": True,
                        "workers": 0,
                        "ffmpeg_threads": 2,
                    },
                ],
            },
        )
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["success"] is True
        assert "warning" in data
        assert "wait" in data["warning"].lower()

    def test_save_gpu_config_validates_list(self, client):
        """gpu_config must be a list; non-list values are rejected."""
        resp = client.post(
            "/api/settings",
            headers=_api_headers(),
            json={"gpu_config": "not_a_list"},
        )
        assert resp.status_code == 400
        # Pin the error reason — bare 400 collides with other settings
        # validators that return 400 for unrelated reasons.
        assert "gpu_config must be a list" in resp.get_json()["error"]

    def test_save_gpu_config_filters_invalid_entries(self, client):
        """gpu_config entries without device key are filtered out."""
        resp = client.post(
            "/api/settings",
            headers=_api_headers(),
            json={
                "gpu_config": [
                    {
                        "device": "cuda",
                        "name": "GPU",
                        "type": "nvidia",
                        "enabled": True,
                        "workers": 1,
                        "ffmpeg_threads": 2,
                    },
                    {"name": "no_device"},
                    "string_entry",
                    None,
                ],
            },
        )
        assert resp.status_code == 200
        get_resp = client.get("/api/settings", headers=_api_headers())
        saved = get_resp.get_json()["gpu_config"]
        assert len(saved) == 1
        assert saved[0]["device"] == "cuda"

    def test_save_log_settings(self, client):
        """log_level, log_rotation_size and log_retention_count are read back as posted."""
        resp = client.post(
            "/api/settings",
            headers=_api_headers(),
            json={
                "log_level": "DEBUG",
                "log_rotation_size": "5 MB",
                "log_retention_count": 4,
            },
        )
        assert resp.status_code == 200
        assert resp.get_json()["success"] is True

        # Round-trip: GET back and verify each value persisted.
        get_resp = client.get("/api/settings", headers=_api_headers())
        assert get_resp.status_code == 200
        body = get_resp.get_json()
        assert body["log_level"] == "DEBUG"
        assert body["log_rotation_size"] == "5 MB"
        assert body["log_retention_count"] == 4

    @patch("media_preview_generator.logging_config.setup_logging")
    def test_logging_is_rebuilt_only_when_a_log_value_changes(self, mock_setup_logging, client):
        """The Settings page posts the log fields on every autosave."""
        same = {"log_level": "INFO", "log_rotation_size": "10 MB", "log_retention_count": 5}

        assert client.post("/api/settings", headers=_api_headers(), json=same).status_code == 200
        mock_setup_logging.assert_not_called()

        changed = {**same, "log_retention_count": 7}
        assert client.post("/api/settings", headers=_api_headers(), json=changed).status_code == 200
        mock_setup_logging.assert_called_once_with(log_level="INFO", rotation="10 MB", retention=7)

    @patch("media_preview_generator.logging_config.setup_logging")
    def test_update_log_level(self, mock_setup_logging, client):
        """PUT /api/settings/log-level saves the level and applies it with the saved rotation and retention."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        get_settings_manager().update({"log_rotation_size": "3 MB", "log_retention_count": 2})

        resp = client.put(
            "/api/settings/log-level",
            headers=_api_headers(),
            json={"log_level": "debug"},
        )

        assert resp.status_code == 200
        assert resp.get_json() == {"success": True, "log_level": "DEBUG"}
        mock_setup_logging.assert_called_once_with(log_level="DEBUG", rotation="3 MB", retention=2)
        assert client.get("/api/settings", headers=_api_headers()).get_json()["log_level"] == "DEBUG"

    def test_update_log_level_invalid(self, client):
        """Test invalid log level returns 400."""
        resp = client.put(
            "/api/settings/log-level",
            headers=_api_headers(),
            json={"log_level": "INVALID"},
        )
        assert resp.status_code == 400
        # Pin the validation reason — production returns the list of
        # valid levels in the message; a regression that 400s for an
        # unrelated reason (e.g. shape validation) would have passed.
        assert "Invalid log level" in resp.get_json()["error"]

    def test_update_log_level_without_log_level_keeps_the_stored_level(self, client):
        """A body under another key is refused; it must not be read as INFO and saved over the level."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        get_settings_manager().set("log_level", "ERROR")

        resp = client.put("/api/settings/log-level", headers=_api_headers(), json={"level": "DEBUG"})

        assert resp.status_code == 400
        assert get_settings_manager().get("log_level") == "ERROR"

    def test_get_settings_returns_webhook_retry_defaults(self, client):
        """GET /api/settings returns default webhook_retry_count and webhook_retry_delay."""
        resp = client.get("/api/settings", headers=_api_headers())
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["webhook_retry_count"] == 5
        assert data["webhook_retry_delay"] == 30

    def test_save_webhook_retry_settings(self, client):
        """POST /api/settings persists webhook_retry_count and webhook_retry_delay."""
        resp = client.post(
            "/api/settings",
            headers=_api_headers(),
            json={"webhook_retry_count": 3, "webhook_retry_delay": 60},
        )
        assert resp.status_code == 200
        assert resp.get_json()["success"] is True

        resp2 = client.get("/api/settings", headers=_api_headers())
        data = resp2.get_json()
        assert data["webhook_retry_count"] == 3
        assert data["webhook_retry_delay"] == 60

    def test_get_settings_defaults_incoming_priority_to_high(self, client):
        """Issue #285 — a fresh install must default to High.

        The whole point of the feature is that webhook/Recently Added
        work overtakes a full scan without the user configuring anything;
        a Normal default would ship the plumbing and none of the benefit.
        """
        resp = client.get("/api/settings", headers=_api_headers())
        assert resp.status_code == 200
        assert resp.get_json()["incoming_job_priority"] == 1

    @pytest.mark.parametrize(
        ("sent", "expected"),
        [
            (1, 1),
            (2, 2),
            (3, 3),
            ("high", 1),
            ("normal", 2),
            ("low", 3),
            ("HIGH", 1),
        ],
    )
    def test_save_incoming_priority_accepts_ints_and_labels(self, client, sent, expected):
        """Both wire forms round-trip, and both land as an int.

        The UI posts an int; a hand-written settings.json or a script is
        far more likely to use the label. Downstream readers (create_job,
        the gate) compare against ints, so normalisation has to happen
        here rather than at each call site.
        """
        resp = client.post(
            "/api/settings",
            headers=_api_headers(),
            json={"incoming_job_priority": sent},
        )
        assert resp.status_code == 200, resp.get_json()
        assert client.get("/api/settings", headers=_api_headers()).get_json()["incoming_job_priority"] == expected

    def test_loudness_nice_level_defaults_to_10(self, client):
        resp = client.get("/api/settings", headers=_api_headers())
        assert resp.get_json()["loudness_nice_level"] == 10

    @pytest.mark.parametrize("level", [0, 7, 19])
    def test_save_loudness_nice_level_round_trips(self, client, level):
        resp = client.post("/api/settings", headers=_api_headers(), json={"loudness_nice_level": level})
        assert resp.status_code == 200, resp.get_json()
        assert client.get("/api/settings", headers=_api_headers()).get_json()["loudness_nice_level"] == level

    @pytest.mark.parametrize("bad", [20, -1, "x"])
    def test_save_loudness_nice_level_rejects_out_of_range_or_non_numbers(self, client, bad):
        resp = client.post("/api/settings", headers=_api_headers(), json={"loudness_nice_level": bad})
        assert resp.status_code == 400, resp.get_json()
        assert "loudness_nice_level" in resp.get_json()["error"]
        assert client.get("/api/settings", headers=_api_headers()).get_json()["loudness_nice_level"] == 10

    @staticmethod
    def _two_routing_rules(monkeypatch) -> None:
        from media_preview_generator.jobs import routing

        def never(media_info):
            return None

        monkeypatch.setattr(
            routing,
            "RULES",
            (
                routing.Rule("av1", "AV1 on GPUs", "AV1 files need a GPU.", routing.NEEDS, False, never),
                routing.Rule("vc1", "VC-1 on GPUs", "VC-1 files need a GPU.", routing.NEEDS, False, never),
            ),
        )

    def test_every_routing_rule_starts_on_its_default(self, client):
        resp = client.get("/api/settings", headers=_api_headers())

        assert resp.get_json()["routing_rules"] == {"dolby_vision": True, "hdr": False}

    def test_save_routing_rules_round_trips_and_a_partial_post_keeps_the_other_rules(self, client, monkeypatch):
        from media_preview_generator.web.settings_manager import get_settings_manager

        self._two_routing_rules(monkeypatch)
        for posted, expected in (
            ({"av1": True}, {"av1": True, "vc1": False}),
            ({"vc1": True}, {"av1": True, "vc1": True}),
            ({"av1": False}, {"av1": False, "vc1": True}),
        ):
            resp = client.post("/api/settings", headers=_api_headers(), json={"routing_rules": posted})
            assert resp.status_code == 200, resp.get_json()
            assert get_settings_manager().get("routing_rules") == expected
            assert client.get("/api/settings", headers=_api_headers()).get_json()["routing_rules"] == expected

    @pytest.mark.parametrize("bad", [{"nope": True}, {"av1": "true"}, {"av1": 1}, {"av1": None}, "av1", ["av1"]])
    def test_save_routing_rules_rejects_unknown_rules_and_anything_but_booleans(self, client, monkeypatch, bad):
        self._two_routing_rules(monkeypatch)

        resp = client.post("/api/settings", headers=_api_headers(), json={"routing_rules": bad})

        assert resp.status_code == 400, resp.get_json()
        assert "routing_rules" in resp.get_json()["error"]
        assert client.get("/api/settings", headers=_api_headers()).get_json()["routing_rules"] == {
            "av1": False,
            "vc1": False,
        }

    def test_a_hand_edited_non_boolean_or_a_rule_since_removed_reads_as_off(self, client, monkeypatch):
        from media_preview_generator.web.settings_manager import get_settings_manager

        self._two_routing_rules(monkeypatch)
        get_settings_manager().set("routing_rules", {"av1": "true", "gone": True})

        assert client.get("/api/settings", headers=_api_headers()).get_json()["routing_rules"] == {
            "av1": False,
            "vc1": False,
        }

    @pytest.mark.parametrize("bad", [0, 4, -1, "urgent", "", None, True, 1.5])
    def test_save_incoming_priority_rejects_unknown_values(self, client, bad):
        """Reject rather than silently coerce to Normal.

        ``True`` is in the list deliberately: ``True in {1: "high"}`` is
        True in Python, so a stray JSON ``true`` would validate as High
        unless bools are excluded explicitly.
        """
        resp = client.post(
            "/api/settings",
            headers=_api_headers(),
            json={"incoming_job_priority": bad},
        )
        assert resp.status_code == 400, f"{bad!r} must be rejected, got {resp.get_json()!r}"
        assert "incoming_job_priority" in resp.get_json()["error"]
        # And nothing was persisted — the default still stands.
        assert client.get("/api/settings", headers=_api_headers()).get_json()["incoming_job_priority"] == 1

    def test_get_settings_defaults_on_a_fresh_install(self, client):
        data = client.get("/api/settings", headers=_api_headers()).get_json()

        assert data["plex_url"] == ""
        assert data["gpu_threads"] == 0
        assert data["thumbnail_interval"] == 10
        assert data["plex_token"] == ""


# ---------------------------------------------------------------------------
# Setup Wizard API
# ---------------------------------------------------------------------------


class TestSetupWizardAPI:
    """Test /api/setup/* endpoints."""

    @pytest.mark.parametrize("set_up", [False, True], ids=["fresh-install", "set-up"])
    def test_get_setup_status_no_auth(self, client, set_up):
        """The status is readable without signing in and reports what is saved."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        sm.set("setup_complete", set_up)
        if set_up:
            plex = {"id": "p", "type": "plex", "enabled": True, "url": "http://plex:32400", "auth": {"token": "token"}}
            sm.update({"plex_url": "http://plex:32400", "plex_token": "token", "media_servers": [plex]})

        resp = client.get("/api/setup/status")

        assert resp.status_code == 200
        data = resp.get_json()
        assert data["configured"] is set_up
        assert data["setup_complete"] is set_up
        assert data["plex_authenticated"] is set_up

    def test_get_setup_state(self, client):
        # Seed step=2 first so we can verify the GET surfaces the value
        # — key-presence alone never proved the route reads from storage.
        saved = client.post(
            "/api/setup/state",
            headers=_api_headers(),
            json={"step": 2, "data": {"plex_url": "http://seeded:32400"}},
        )
        assert saved.status_code == 200
        assert saved.get_json()["success"] is True
        resp = client.get("/api/setup/state", headers=_api_headers())
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["step"] == 2
        # Also pin the data shape — it must always be a dict, not None.
        assert isinstance(data.get("data"), dict)
        assert data["data"].get("plex_url") == "http://seeded:32400"

    @pytest.mark.parametrize(
        "body",
        [{"step": "2"}, {"step": None}, {"step": True}, {"step": 2.5}, {"step": 2, "data": []}, {"data": None}],
    )
    def test_setup_state_of_the_wrong_shape_is_refused_and_not_stored(self, client, body):
        client.post("/api/setup/state", headers=_api_headers(), json={"step": 3, "data": {"name": "Home"}})

        resp = client.post("/api/setup/state", headers=_api_headers(), json=body)

        assert resp.status_code == 400
        assert "step" in resp.get_json()["error"]
        stored = client.get("/api/setup/state", headers=_api_headers()).get_json()
        assert stored == {"step": 3, "data": {"name": "Home"}}

    def test_complete_setup(self, client):
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        # Fixture pre-marks setup complete; clear it so we can assert the
        # endpoint actually flips it (not just returns success while the
        # underlying state stays whatever it was).
        sm.set("setup_complete", False)
        assert sm.is_setup_complete() is False

        resp = client.post("/api/setup/complete", headers=_api_headers())
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["success"] is True
        assert data["redirect"] == "/"
        assert sm.is_setup_complete() is True

    def test_set_setup_token_mismatch(self, client):
        resp = client.post(
            "/api/setup/set-token",
            headers=_api_headers(),
            json={"token": "new-token-1234", "confirm_token": "different"},
        )
        assert resp.status_code == 400
        assert "match" in resp.get_json()["error"].lower()

    def test_set_setup_token_too_short(self, client, monkeypatch):
        # The fixture sets WEB_AUTH_TOKEN, so the env-control gate would
        # otherwise short-circuit with a different error. Bypass it so
        # we exercise the real length-validation branch.
        monkeypatch.setattr(
            "media_preview_generator.web.auth.is_token_env_controlled",
            lambda: False,
        )
        resp = client.post(
            "/api/setup/set-token",
            headers=_api_headers(),
            json={"token": "short", "confirm_token": "short"},
        )
        assert resp.status_code == 400
        # Pin the reason — bare 400 collides with the mismatch / env paths.
        assert "8 characters" in resp.get_json()["error"]


class TestParamToBool:
    """Test param_to_bool uses the same truthy set as config.py."""

    def test_none_returns_default(self):
        from media_preview_generator.web.routes import param_to_bool

        assert param_to_bool(None, True) is True
        assert param_to_bool(None, False) is False

    def test_bool_passthrough(self):
        from media_preview_generator.web.routes import param_to_bool

        assert param_to_bool(True, False) is True
        assert param_to_bool(False, True) is False

    def test_truthy_strings(self):
        from media_preview_generator.web.routes import param_to_bool

        for val in ("true", "1", "yes", "True", "YES", " true "):
            assert param_to_bool(val, False) is True, f"Expected True for {val!r}"

    def test_falsy_strings(self):
        from media_preview_generator.web.routes import param_to_bool

        for val in ("false", "0", "no", "off", "anything", ""):
            assert param_to_bool(val, True) is False, f"Expected False for {val!r}"


# ---------------------------------------------------------------------------
# validate-plex-config-folder endpoint
# ---------------------------------------------------------------------------


class TestValidatePlexConfigFolder:
    """Validate the new structural check used by Servers > Edit Plex."""

    def test_valid_plex_structure_returns_shard_count(self, client, tmp_path, monkeypatch):
        plex_root = tmp_path / "plex"
        localhost = plex_root / "Media" / "localhost"
        localhost.mkdir(parents=True)
        for d in "0123456789abcdef":
            (localhost / d).mkdir()

        # PLEX_DATA_ROOT is captured into api_settings.py at import time;
        # rebinding the module-level attr there is what actually changes the
        # bound name the endpoint reads.
        from media_preview_generator.web.routes import api_settings

        monkeypatch.setattr(api_settings, "PLEX_DATA_ROOT", str(tmp_path))

        resp = client.post(
            "/api/settings/validate-plex-config-folder",
            headers=_api_headers(),
            json={"path": str(plex_root)},
        )
        body = resp.get_json()
        assert body["exists"] is True
        assert body["valid_plex_structure"] is True
        assert body["shard_count"] == 16
        assert "16 of 16" in body["detail"]

    def test_missing_media_folder_reports_clear_error(self, client, tmp_path, monkeypatch):
        not_plex = tmp_path / "random"
        not_plex.mkdir()
        from media_preview_generator.web.routes import api_settings

        monkeypatch.setattr(api_settings, "PLEX_DATA_ROOT", str(tmp_path))

        resp = client.post(
            "/api/settings/validate-plex-config-folder",
            headers=_api_headers(),
            json={"path": str(not_plex)},
        )
        body = resp.get_json()
        assert body["exists"] is True
        assert body["valid_plex_structure"] is False
        # The whole message: other errors also mention "media".
        assert "No Media folder inside it" in body["error"], body["error"]
        assert "Is this the Plex config folder?" in body["error"], body["error"]

    def test_outside_root_existing_folder_suggests_docker_bind(self, client, tmp_path, monkeypatch):
        """A real folder outside PLEX_DATA_ROOT gets the Docker mount to add."""
        # PLEX_DATA_ROOT is somewhere ELSE; the typed path is a real
        # directory but cannot satisfy the root constraint.
        plex_root = tmp_path / "plex"
        plex_root.mkdir()
        outside = tmp_path / "config" / "plex"
        outside.mkdir(parents=True)

        from media_preview_generator.web.routes import api_settings

        monkeypatch.setattr(api_settings, "PLEX_DATA_ROOT", str(plex_root))

        resp = client.post(
            "/api/settings/validate-plex-config-folder",
            headers=_api_headers(),
            json={"path": str(outside)},
        )
        body = resp.get_json()
        # Folder *does* exist on disk (just not in the allowed root).
        assert body["exists"] is True
        assert body["valid_plex_structure"] is False
        # The error must surface the actual root path AND a Docker -v
        # example so the user knows how to fix it.
        assert str(plex_root) in body["error"]
        assert "-v" in body["error"]
        assert "outside the allowed" not in body["error"]

    def test_outside_root_nonexistent_folder_suggests_mount(self, client, tmp_path, monkeypatch):
        """Same constraint, different starting point: the typed path
        doesn't even exist on disk. Message should still tell the user
        the path must be inside PLEX_DATA_ROOT and how to mount it."""
        plex_root = tmp_path / "plex"
        plex_root.mkdir()

        from media_preview_generator.web.routes import api_settings

        monkeypatch.setattr(api_settings, "PLEX_DATA_ROOT", str(plex_root))

        resp = client.post(
            "/api/settings/validate-plex-config-folder",
            headers=_api_headers(),
            json={"path": "/definitely/not/a/real/path"},
        )
        body = resp.get_json()
        assert body["exists"] is False
        assert body["valid_plex_structure"] is False
        assert str(plex_root) in body["error"]
        assert "-v" in body["error"]

    @pytest.mark.parametrize(
        ("folders", "path", "expected"),
        [
            (
                [],
                "plex\x00evil",
                {
                    "exists": False,
                    "valid_plex_structure": False,
                    "error": "Invalid path. Enter the full path, starting with /.",
                },
            ),
            ([], "plex/absent", {"exists": False, "valid_plex_structure": False, "error": "Folder not found"}),
            (
                ["plex/Media"],
                "plex",
                {
                    "exists": True,
                    "valid_plex_structure": False,
                    "error": "No Media/localhost folder inside it. Is this the Plex config folder?",
                },
            ),
            (
                ["plex/Media/localhost"],
                "plex",
                {"valid_plex_structure": True, "shard_count": 0, "writable": True, "error": None},
            ),
            (
                ["plex/Media/localhost/a", "plex/Media/localhost/b"],
                "plex",
                {"valid_plex_structure": True, "shard_count": 2, "writable": True, "error": None},
            ),
        ],
        ids=["null-byte", "not-found", "no-localhost", "no-hash-folders", "new-structure"],
    )
    def test_validation_outcomes(self, client, tmp_path, monkeypatch, folders, path, expected):
        from media_preview_generator.web.routes import api_settings

        monkeypatch.setattr(api_settings, "PLEX_DATA_ROOT", str(tmp_path))
        for folder in folders:
            (tmp_path / folder).mkdir(parents=True)

        body = client.post(
            "/api/settings/validate-plex-config-folder",
            headers=_api_headers(),
            json={"path": f"{tmp_path}/{path}"},
        ).get_json()

        assert {key: body[key] for key in expected} == expected

    def test_an_empty_path_is_neither_found_nor_an_error(self, client):
        body = client.post(
            "/api/settings/validate-plex-config-folder", headers=_api_headers(), json={"path": ""}
        ).get_json()

        assert (body["exists"], body["valid_plex_structure"], body["error"]) == (False, False, None)

    def test_a_folder_the_app_cannot_write_to_is_flagged(self, client, tmp_path, monkeypatch):
        from media_preview_generator.web.routes import api_settings

        monkeypatch.setattr(api_settings, "PLEX_DATA_ROOT", str(tmp_path))
        (tmp_path / "plex" / "Media" / "localhost").mkdir(parents=True)
        monkeypatch.setattr(api_settings.os, "access", lambda path, mode: False)

        body = client.post(
            "/api/settings/validate-plex-config-folder",
            headers=_api_headers(),
            json={"path": str(tmp_path / "plex")},
        ).get_json()

        assert body["valid_plex_structure"] is True
        assert body["writable"] is False
        assert "can't write to that folder" in body["error"]

    def test_a_localhost_folder_that_cannot_be_listed_is_accepted_with_no_hash_folders_counted(
        self, client, plex_root, monkeypatch
    ):
        (plex_root / "Media" / "localhost").mkdir(parents=True)

        def refuse(path):
            raise PermissionError(13, "Permission denied", path)

        monkeypatch.setattr("media_preview_generator.config.validation.os.listdir", refuse)

        inline = client.post(
            "/api/settings/validate-plex-config-folder", json={"path": str(plex_root)}, headers=_api_headers()
        )

        assert (inline.get_json()["valid_plex_structure"], inline.get_json()["shard_count"]) == (True, 0)


class TestValidateJellyfinConfigFolder:
    """Inline structural check used by Servers > Edit Jellyfin (off-media field).
    Mirrors the Plex validator; shares looks_like_jellyfin_config_dir."""

    def _post(self, client, path):
        return client.post(
            "/api/settings/validate-jellyfin-config-folder",
            headers=_api_headers(),
            json={"path": path},
        )

    def test_valid_jellyfin_config_dir(self, client, tmp_path):
        cfg = tmp_path / "jellyfin-config"
        (cfg / "data").mkdir(parents=True)  # the data/ marker
        body = self._post(client, str(cfg)).get_json()
        assert body["exists"] is True
        assert body["valid_jellyfin_structure"] is True
        assert body["writable"] is True
        assert body["error"] is None
        assert "Jellyfin config folder" in body["detail"]

    def test_valid_via_plugins_marker_only(self, client, tmp_path):
        cfg = tmp_path / "jf-cfg"
        (cfg / "plugins").mkdir(parents=True)  # leniency: plugins/ alone is enough
        body = self._post(client, str(cfg)).get_json()
        assert body["valid_jellyfin_structure"] is True

    def test_missing_folder_reports_not_found(self, client, tmp_path):
        body = self._post(client, str(tmp_path / "nope")).get_json()
        assert body["exists"] is False
        assert body["valid_jellyfin_structure"] is False
        assert "not found" in body["error"].lower()

    def test_wrong_folder_rejected_with_clear_error(self, client, tmp_path):
        """A real, writable dir that's a media folder (no Jellyfin markers) must
        be flagged — the exact mistake the user hit."""
        media = tmp_path / "Movies"
        media.mkdir()
        (media / "Movie.mkv").write_bytes(b"\x00")
        body = self._post(client, str(media)).get_json()
        assert body["exists"] is True
        assert body["valid_jellyfin_structure"] is False
        assert "doesn't look like Jellyfin's config folder" in body["error"]

    def test_empty_path_is_neutral(self, client):
        body = self._post(client, "").get_json()
        assert body["exists"] is False
        assert body["error"] is None  # neutral — no nag on an empty field

    @posix_not_root
    def test_valid_structure_but_read_only_is_flagged(self, client, tmp_path):
        """The '/config mounted :ro' mistake: structure is right but not writable.
        Must report valid_structure=True, writable=False with a clear error."""
        cfg = tmp_path / "jf-ro"
        (cfg / "data").mkdir(parents=True)
        os.chmod(cfg, 0o555)
        try:
            body = self._post(client, str(cfg)).get_json()
        finally:
            os.chmod(cfg, 0o755)  # restore so tmp cleanup can remove it
        assert body["exists"] is True
        assert body["valid_jellyfin_structure"] is True
        assert body["writable"] is False
        assert "can't write to that folder" in body["error"].lower()


class TestSettingsValueBounds:
    """A saved value that load_config rejects would stop every later job from starting, so Save refuses it."""

    @pytest.mark.parametrize(
        "payload",
        [
            {"thumbnail_interval": 0},
            {"thumbnail_interval": 61},
            {"thumbnail_quality": 11},
            {"tonemap_algorithm": "bogus"},
            {"log_level": "LOUD"},
            {"log_level": 5},
        ],
    )
    def test_out_of_range_value_is_a_400(self, client, payload):
        resp = client.post("/api/settings", headers=_api_headers(), json=payload)
        assert resp.status_code == 400

    @pytest.mark.parametrize("value", ["false", "true", 0, 1, None])
    def test_a_frame_cache_switch_that_is_not_true_or_false_is_a_400(self, client, value):
        from media_preview_generator.web.settings_manager import get_settings_manager

        before = get_settings_manager().get("frame_reuse")

        resp = client.post("/api/settings", headers=_api_headers(), json={"frame_reuse": {"enabled": value}})

        assert resp.status_code == 400
        assert resp.get_json()["error"] == "frame_reuse enabled must be true or false"
        assert get_settings_manager().get("frame_reuse") == before

    def test_non_numeric_frame_reuse_is_a_400(self, client):
        resp = client.post("/api/settings", headers=_api_headers(), json={"frame_reuse": {"ttl_minutes": "soon"}})
        assert resp.status_code == 400
