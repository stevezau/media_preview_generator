"""What POST /api/settings and its neighbours accept, refuse, merge and give back."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.web.routes import api_settings
from media_preview_generator.web.routes.job_runner import _job_retry_budget
from media_preview_generator.web.settings_manager import get_settings_manager

SHARED_FLASK_APP = "signed_in"

RECONCILE = "media_preview_generator.web.routes.api_worker_groups.reconcile_group_settings"


@pytest.fixture
def post(client, auth_headers):
    return lambda url="/api/settings", **body: client.post(url, headers=auth_headers, **body)


@pytest.fixture
def save(post):
    return lambda **values: post(json=values)


@pytest.fixture
def read(client, auth_headers):
    return lambda: client.get("/api/settings", headers=auth_headers).get_json()


def _plex_servers() -> list[dict]:
    return [entry for entry in get_settings_manager().get("media_servers") or [] if entry["type"] == "plex"]


class TestSignInTokenReachesThePlexServer:
    """Sign in with Plex saves the token under the flat key; a server entry is what every client is built from."""

    @pytest.mark.parametrize("posted", [{}, {"plex_token": "****"}], ids=["none-posted", "placeholder-posted"])
    def test_a_plex_server_saved_without_a_token_gets_the_signed_in_one(self, save, posted):
        get_settings_manager().plex_token = "signed-in"

        assert save(plex_url="http://a:32400", **posted).status_code == 200

        assert [entry["auth"].get("token") for entry in _plex_servers()] == ["signed-in"]

    def test_a_server_keeps_its_own_token_over_the_signed_in_one(self, save):
        save(plex_url="http://a:32400", plex_token="its-own")
        get_settings_manager().plex_token = "signed-in"

        assert save(plex_url="http://a:32400/").status_code == 200

        assert [entry["auth"]["token"] for entry in _plex_servers()] == ["its-own"]


class TestNewPlexServer:
    def test_the_server_setup_creates_gets_the_default_timeout(self, save):
        assert save(plex_url="http://a:32400", plex_token="t").status_code == 200

        assert [entry["timeout"] for entry in _plex_servers()] == [30]


class TestPlexServerName:
    def test_the_posted_name_names_the_server_and_follows_a_second_pick(self, save, read):
        assert save(plex_url="http://a:32400", plex_name="Living room", plex_token="t").status_code == 200
        assert [entry["name"] for entry in _plex_servers()] == ["Living room"]

        assert save(plex_url="http://b:32400", plex_name="Attic", plex_token="t2").status_code == 200

        assert [(entry["name"], entry["url"]) for entry in _plex_servers()] == [("Attic", "http://b:32400")]
        assert read()["plex_name"] == "Attic"
        assert get_settings_manager().get("plex_name") is None

    def test_setup_posting_the_saved_url_again_keeps_the_name_the_user_chose(self, save):
        save(plex_url="http://a:32400", plex_name="Living room", plex_token="t")
        servers = get_settings_manager().get("media_servers")
        get_settings_manager().set("media_servers", [{**servers[0], "name": "Cinema"}])

        assert save(plex_url="http://a:32400/", plex_name="Living room").status_code == 200

        assert [entry["name"] for entry in _plex_servers()] == ["Cinema"]

    def test_a_blank_name_keeps_the_servers_name(self, save):
        save(plex_url="http://a:32400", plex_name="Living room", plex_token="t")

        assert save(plex_url="http://a:32400", plex_name="  ").status_code == 200

        assert [entry["name"] for entry in _plex_servers()] == ["Living room"]

    def test_picking_the_same_server_again_keeps_the_name_the_user_gave_it(self, save):
        save(plex_url="http://a:32400", plex_name="Living room", plex_token="t")
        entry = {**_plex_servers()[0], "name": "My films"}
        get_settings_manager().set("media_servers", [entry])

        assert save(plex_url="http://a:32400/", plex_name="Living room").status_code == 200

        assert [entry["name"] for entry in _plex_servers()] == ["My films"]

    def test_a_stored_top_level_name_is_not_reported_without_a_plex_server(self, read):
        get_settings_manager().set("plex_name", "Home Plex")

        assert read()["plex_name"] == ""


class TestSignedInPlexToken:
    """The token Plex sign-in saved fills a server that has none, for that server's saved address only."""

    @staticmethod
    def _entry_without_token(save) -> None:
        save(plex_url="http://a:32400", plex_name="Living room")
        get_settings_manager().plex_token = "signed-in"

    @pytest.mark.parametrize("posted", [{}, {"plex_token": "****"}], ids=["no-token", "masked"])
    def test_a_server_saved_without_a_token_gets_the_signed_in_one(self, save, posted):
        self._entry_without_token(save)

        assert save(plex_url="http://a:32400", **posted).status_code == 200

        assert [entry["auth"] for entry in _plex_servers()] == [{"method": "token", "token": "signed-in"}]

    def test_it_is_never_attached_to_an_address_the_save_chose(self, save):
        self._entry_without_token(save)

        assert save(plex_url="http://elsewhere:32400").status_code == 200

        assert [entry["auth"] for entry in _plex_servers()] == [{}]

    def test_a_servers_own_token_is_kept(self, save):
        save(plex_url="http://a:32400", plex_token="own")
        get_settings_manager().plex_token = "signed-in"

        assert save(plex_url="http://a:32400").status_code == 200

        assert [entry["auth"]["token"] for entry in _plex_servers()] == ["own"]


class TestSavedTokenStaysOnItsAddress:
    """As on the Servers page: a saved token is only sent to the scheme, host and port it was saved with."""

    @pytest.mark.parametrize("url", ["http://elsewhere:32400", "https://a:32400", "http://a:8080"])
    @pytest.mark.parametrize("posted", [{}, {"plex_token": "****"}, {"plex_token": ""}], ids=["none", "mask", "blank"])
    def test_moving_the_address_without_the_token_is_refused(self, save, url, posted):
        save(plex_url="http://a:32400", plex_token="saved")
        before = get_settings_manager().get_all()

        resp = save(plex_url=url, thumbnail_quality=2, **posted)

        assert resp.status_code == 400
        assert "enter its token or sign in again" in resp.get_json()["error"]
        assert get_settings_manager().get_all() == before

    def test_the_token_sent_with_the_new_address_is_saved(self, save):
        save(plex_url="http://a:32400", plex_token="saved")

        assert save(plex_url="http://elsewhere:32400", plex_token="new").status_code == 200

        entry = _plex_servers()[0]
        assert (entry["url"], entry["auth"]["token"]) == ("http://elsewhere:32400", "new")

    def test_another_path_on_the_same_address_keeps_the_token(self, save):
        save(plex_url="http://a:32400", plex_token="saved")

        assert save(plex_url="http://a:32400/plex").status_code == 200

        assert _plex_servers()[0]["auth"]["token"] == "saved"


BAD_VALUES = [
    ("log_rotation_size", " MB"),
    ("log_rotation_size", "abc"),
    ("log_rotation_size", None),
    ("log_rotation_size", "0 MB"),
    ("log_rotation_size", "-1 MB"),
    ("log_rotation_size", "101 MB"),
    ("log_retention_count", 0),
    ("log_retention_count", 51),
    ("job_history_days", 0),
    ("job_history_days", -1),
    ("job_history_days", 366),
    ("job_history_days", 999999),
    ("webhook_delay", 0),
    ("webhook_delay", 3601),
    ("webhook_delay", True),
    ("webhook_delay", 1.9),
    ("webhook_retry_count", 99999),
    ("webhook_retry_delay", 9),
    ("requeue_max_age_minutes", -5),
    ("config_backup_keep", 0),
    ("config_backup_max_age_days", 366),
    ("scan_workers", 257),
    ("gpu_threads", -1),
    ("frame_reuse", {"enabled": "false"}),
    ("frame_reuse", {"ttl_minutes": 1.5}),
    ("webhook_secret", 12345),
]


class TestValuesOutOfRange:
    @pytest.mark.parametrize(("key", "value"), BAD_VALUES)
    def test_is_refused_and_nothing_is_stored(self, save, key, value):
        before = get_settings_manager().get_all()

        resp = save(**{key: value})

        assert resp.status_code == 400, resp.get_data(as_text=True)
        assert key in resp.get_json()["error"]
        assert get_settings_manager().get_all() == before

    def test_an_infinite_number_is_refused(self, post):
        resp = post(data='{"thumbnail_interval": Infinity}', content_type="application/json")

        assert resp.status_code == 400

    @pytest.mark.parametrize(("sent", "stored"), [("5 MB", "5 MB"), (" 100mb ", "100 MB")])
    def test_a_rotation_size_in_megabytes_is_stored(self, save, sent, stored):
        assert save(log_rotation_size=sent).status_code == 200

        assert get_settings_manager().get("log_rotation_size") == stored


class TestValuesStoredBeforeTheyWereChecked:
    """The Settings page posts every field on each save, so a stored value must never make that save fail."""

    @pytest.mark.parametrize(
        ("key", "stored", "shown"),
        [
            ("webhook_retry_count", 99999, 10),
            ("webhook_delay", "soon", 60),
            ("requeue_max_age_minutes", -5, 5),
            ("config_backup_keep", 0, 1),
            ("log_retention_count", 0, 1),
            ("job_history_days", 0, 30),
            ("job_history_days", "x", 30),
        ],
    )
    def test_is_shown_inside_its_range(self, read, key, stored, shown):
        get_settings_manager().set(key, stored)

        assert read()[key] == shown

    @pytest.mark.parametrize(("key", "stored"), [("job_history_days", 730), ("log_rotation_size", "500 MB")])
    def test_a_larger_value_is_shown_and_survives_a_save_of_the_page(self, save, read, key, stored):
        get_settings_manager().set(key, stored)

        shown = read()[key]
        resp = save(**{key: shown, "thumbnail_quality": 3})

        assert shown == stored
        assert resp.status_code == 200, resp.get_data(as_text=True)
        assert get_settings_manager().get(key) == stored


class TestFrameReuse:
    def test_a_post_naming_one_key_keeps_the_others(self, save):
        save(frame_reuse={"enabled": True, "ttl_minutes": 240, "max_cache_disk_mb": 8192})

        assert save(frame_reuse={"enabled": False}).status_code == 200

        assert get_settings_manager().get("frame_reuse") == {
            "enabled": False,
            "ttl_minutes": 240,
            "max_cache_disk_mb": 8192,
        }


class TestWebhookSecret:
    def test_is_stored_without_the_space_around_it(self, save):
        assert save(webhook_secret=" padded-secret ").status_code == 200

        assert get_settings_manager().get("webhook_secret") == "padded-secret"

    def test_one_stored_with_a_space_is_not_rotated_by_the_page_resending_it(self, save):
        get_settings_manager().set("webhook_secret", " padded-secret ")

        with patch.object(api_settings, "reregister_plex_webhooks_after_secret_rotation") as rotate:
            assert save(webhook_secret=" padded-secret ").status_code == 200

        rotate.assert_not_called()
        assert get_settings_manager().get("webhook_secret") == " padded-secret "


class TestWorkerChanges:
    def test_a_failed_reconcile_is_reported_beside_the_no_workers_warning(self, save):
        get_settings_manager().update({"gpu_config": [], "cpu_threads": 1})

        with patch(RECONCILE, return_value="live refresh failed"):
            resp = save(cpu_threads=0)

        warning = resp.get_json()["warning"]
        assert "live refresh failed" in warning
        assert "No workers are enabled" in warning

    def test_settings_without_worker_groups_still_apply_to_the_pool(self, save):
        settings = get_settings_manager()
        settings.apply_changes(updates={"gpu_config": [], "cpu_threads": 1}, deletes=["worker_groups"])

        with patch(RECONCILE, return_value=None) as reconcile:
            resp = save(cpu_threads=3)

        assert resp.status_code == 200
        reconcile.assert_called_once_with(settings)
        assert settings.cpu_threads == 3


def test_stored_blocks_are_read_under_the_settings_lock(save, monkeypatch):
    lock = get_settings_manager()._lock
    held: list[bool] = []
    validate = api_settings._validate_and_coerce_settings_updates

    def recording(*args, **kwargs):
        held.append(lock._is_owned())
        return validate(*args, **kwargs)

    monkeypatch.setattr(api_settings, "_validate_and_coerce_settings_updates", recording)

    assert save(thumbnail_quality=3).status_code == 200

    assert held == [True]


class TestLogLevel:
    @pytest.mark.parametrize("body", [{}, {"level": "DEBUG"}, {"log_level": ""}, {"log_level": None}])
    def test_a_call_without_log_level_changes_nothing(self, client, auth_headers, body):
        get_settings_manager().set("log_level", "WARNING")

        resp = client.put("/api/settings/log-level", headers=auth_headers, json=body)

        assert resp.status_code == 400
        assert "log_level" in resp.get_json()["error"]
        assert get_settings_manager().get("log_level") == "WARNING"


WRONG_TYPES = [
    ("/api/settings/validate-local-path", {"path": 5}),
    ("/api/settings/validate-plex-config-folder", {"path": ["/plex"]}),
    ("/api/settings/validate-jellyfin-config-folder", {"path": 5}),
    ("/api/settings/backups/restore", {"file": 5}),
    ("/api/settings/backups/restore", {"file": "settings.json", "backup": 5}),
    ("/api/setup/validate-paths", {"plex_config_folder": 5}),
    ("/api/setup/validate-paths", {"plex_videos_path_mapping": 5}),
    ("/api/setup/validate-paths", {"path_mappings": [{"local_prefix": 5}]}),
    ("/api/setup/set-token", {"token": 12345678, "confirm_token": 12345678}),
    ("/api/setup/set-token", {"token": None, "confirm_token": None}),
    ("/api/setup/set-token", {"token": list("abcdefgh"), "confirm_token": list("abcdefgh")}),
    ("/api/settings", {"gpu_config": [{"device": "cuda:0", "enabled": True, "workers": "2"}]}),
    ("/api/settings", {"gpu_config": [{"device": ["x"], "workers": 1}]}),
    ("/api/settings", {"markers": {"sources": [{"id": ["chapters"]}]}}),
]


@pytest.mark.parametrize(("url", "body"), WRONG_TYPES)
def test_a_value_of_the_wrong_type_is_a_400(post, url, body):
    get_settings_manager().set("markers", {"sources": [{"id": "chapters", "enabled": True}]})

    resp = post(url, json=body)

    assert resp.status_code == 400, resp.get_data(as_text=True)
    assert resp.get_json()["error"]


@pytest.mark.parametrize(
    "members",
    [5, [{"id": "m1", "resource": "gpu", "device": ["x"], "node": "tower", "count": 1, "job_types": []}]],
    ids=["members-not-a-list", "device-is-a-list"],
)
def test_a_worker_group_of_the_wrong_shape_is_a_400(client, auth_headers, members):
    settings = get_settings_manager()
    group = {"id": "g1", "name": "G", "enabled": True, "availability": {"mode": "always"}, "members": members}

    resp = client.put(
        "/api/worker-groups",
        headers=auth_headers,
        json={"revision": settings.worker_groups_revision, "groups": [group]},
    )

    assert resp.status_code == 400
    assert resp.get_json()["error"]


@pytest.mark.parametrize(
    ("shards", "detail"),
    [
        (0, "new Plex config folder: Media/localhost has no hash folders yet. They appear as previews are made."),
        (3, "new Plex config folder: only 3 of 16 hash folders so far. The rest appear as previews are made."),
        (10, "valid Plex structure (10 of 16 hash folders under Media/localhost)"),
    ],
)
def test_the_plex_folder_detail_reads_after_looks_like_a(post, tmp_path, monkeypatch, shards, detail):
    monkeypatch.setattr(api_settings, "PLEX_DATA_ROOT", str(tmp_path))
    (tmp_path / "Media" / "localhost").mkdir(parents=True)
    for shard in "0123456789abcdef"[:shards]:
        (tmp_path / "Media" / "localhost" / shard).mkdir()

    resp = post("/api/settings/validate-plex-config-folder", json={"path": str(tmp_path)})

    assert resp.get_json()["detail"] == detail


@pytest.mark.parametrize(
    ("job_config", "stored", "expected"),
    [
        ({}, {"webhook_retry_count": 99999, "webhook_retry_delay": 5}, (10, 10)),
        ({}, {"webhook_retry_count": 0, "webhook_retry_delay": 60}, (0, 60)),
        ({}, {"webhook_retry_count": "many"}, (5, 30)),
        ({"webhook_retry_count": 2, "webhook_retry_delay": 999}, {"webhook_retry_count": 7}, (2, 300)),
    ],
    ids=["clamped", "off", "not-a-number", "the-job's-own"],
)
def test_a_jobs_retry_budget(job_config, stored, expected):
    settings = MagicMock()
    settings.get.side_effect = lambda key, default=None: stored.get(key, default)

    assert _job_retry_budget(job_config, settings) == expected
