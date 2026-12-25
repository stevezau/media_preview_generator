"""What becomes of a webhook delivery: its job, its history entries, and what a resend or a replaced file gets."""

import io
import json
import threading
from unittest.mock import patch

import pytest
from loguru import logger

from media_preview_generator.servers.registry import saved_server_configs
from media_preview_generator.web import webhook_arr, webhook_batching, webhook_history
from media_preview_generator.web.job_details import job_library_scope
from media_preview_generator.web.job_models import JobStatus
from media_preview_generator.web.jobs import get_job_manager
from media_preview_generator.web.settings_manager import get_settings_manager, reset_settings_manager

TOKEN = "test-token-12345678"
AUTH = {"X-Auth-Token": TOKEN}
EPISODE = "/data/tv/Show/Season 01/Show - S01E01.mkv"

SHARED_FLASK_APP = True
MODULE_APP_ENV = {"CONFIG_DIR": "{config_dir}", "WEB_AUTH_TOKEN": TOKEN, "WEB_PORT": "8099"}
MODULE_APP_SETTINGS = {"setup_complete": True, "webhook_enabled": True}
MODULE_APP_AUTH_TOKEN = TOKEN
MODULE_APP_CONFIG = {"WTF_CSRF_ENABLED": False}


def _server(server_id: str, kind: str, *, previews: bool = True) -> dict:
    return {
        "id": server_id,
        "type": kind,
        "name": server_id.title(),
        "enabled": True,
        "url": f"http://{server_id}.invalid",
        "auth": {},
        "output": {},
        "libraries": [{"id": "1", "name": "TV", "remote_paths": ["/data/tv"], "enabled": previews}],
    }


def _reset_state() -> None:
    import media_preview_generator.web.jobs as jobs_mod

    reset_settings_manager()
    with jobs_mod.job_lock:
        jobs_mod.job_manager = None
    webhook_history.webhook_history.clear()
    webhook_batching.reset_webhook_debounce()


@pytest.fixture(autouse=True)
def app(shared_flask_app):
    _reset_state()
    get_settings_manager().set("media_servers", [_server("plex-a", "plex")])
    get_job_manager()  # it starts timers of its own on first use
    with patch.object(threading, "Timer"), patch.object(webhook_batching, "_kick_early_scan"):
        yield shared_flask_app
    _reset_state()


@pytest.fixture()
def client(app):
    return app.test_client()


@pytest.fixture()
def follow_ups(monkeypatch) -> list[str]:
    """The ids the Intro & Credits and loudness queueing returns; empty means nothing was queued."""
    queued: list[str] = []
    monkeypatch.setattr(webhook_batching, "queue_webhook_jobs", lambda *args, **kwargs: list(queued))
    return queued


@pytest.fixture()
def started():
    with patch("media_preview_generator.web.routes.start_job_async") as start:
        yield start


@pytest.fixture()
def log_lines():
    lines: list[str] = []
    sink = logger.add(lines.append, level="DEBUG", format="{level} {message}")
    yield lines
    logger.remove(sink)


def _jobs() -> list:
    return get_job_manager().get_all_jobs()


def _history(status: str) -> list[dict]:
    return [entry for entry in webhook_history.webhook_history if entry["status"] == status]


def _fire(source: str = "sonarr", server_id: str | None = None) -> None:
    webhook_batching._execute_webhook_job(webhook_batching._debounce_key(source, server_id))


def _sonarr(file_id: int = 1, event_path: str = EPISODE, download_id: str = "dl-1") -> dict:
    return {
        "eventType": "Download",
        "series": {"title": "Show", "path": "/data/tv/Show"},
        "episodes": [{"seasonNumber": 1, "episodeNumber": 1}],
        "episodeFile": {"id": file_id, "path": event_path},
        "downloadId": download_id,
    }


def _import_complete(file_id: int = 1, download_id: str = "dl-1") -> dict:
    payload = _sonarr(download_id=download_id)
    del payload["episodeFile"]
    payload["episodeFiles"] = [{"id": file_id, "path": EPISODE}]
    return payload


class TestLibraryScope:
    @pytest.mark.parametrize("query", ["", "?server_id=plex-a"])
    def test_a_started_webhook_job_stays_in_its_files_library(self, client, follow_ups, started, query):
        get_settings_manager().set("selected_libraries", ["1", "2"])
        client.post(f"/api/webhooks/sonarr{query}", json=_sonarr(), headers=AUTH)

        _fire(server_id="plex-a" if query else None)

        (job,) = _jobs()
        assert "selected_libraries" not in job.config
        configs = saved_server_configs(get_settings_manager().get("media_servers"))
        assert [(row["server_id"], row["library_name"]) for row in job_library_scope(job, configs)] == [
            ("plex-a", "TV")
        ]


class TestHistory:
    def test_a_vendor_webhook_job_gets_a_triggered_entry_with_its_files_and_server(self, follow_ups, started):
        job_id = webhook_batching.create_vendor_webhook_job(
            "plex", EPISODE, server_id="plex-a", server_id_filter="plex-a"
        )

        webhook_batching._execute_webhook_job(f"vendor:{job_id}")

        (entry,) = _history("triggered")
        assert (entry["job_id"], entry["server_name"], entry["files_preview"], entry["path_count"]) == (
            job_id,
            "Plex-A",
            ["Show - S01E01.mkv"],
            1,
        )

    @pytest.mark.parametrize(
        ("url", "body"),
        [
            ("radarr", {"eventType": "Test"}),
            ("radarr", {"eventType": "Grab"}),
            ("radarr", {"eventType": "Download", "movie": {"title": "No path"}}),
            ("sonarr", _sonarr()),
            ("custom", {"file_path": EPISODE}),
        ],
    )
    def test_every_entry_of_a_url_that_names_a_server_carries_it(self, client, follow_ups, url, body):
        client.post(f"/api/webhooks/{url}?server_id=plex-a", json=body, headers=AUTH)

        assert webhook_history.webhook_history
        assert {entry.get("server_id") for entry in webhook_history.webhook_history} == {"plex-a"}

    @pytest.mark.parametrize("enabled", [True, False])
    def test_plex_playback_events_are_not_stored(self, client, enabled):
        get_settings_manager().set("webhook_enabled", enabled)

        resp = client.post("/api/webhooks/plex", json={"event": "media.play"}, headers=AUTH)

        assert resp.status_code == 200
        assert list(webhook_history.webhook_history) == []

    def test_a_history_that_cannot_be_saved_is_a_warning(self, log_lines):
        with patch("media_preview_generator.utils.atomic_json_save_with_backup", side_effect=OSError("disk full")):
            webhook_history.add_history_entry("custom", "Test", "", "test")

        assert any(line.startswith("WARNING Couldn't save the webhook history") for line in log_lines)


class TestResend:
    @pytest.mark.parametrize("server_id", [None, "plex-a"])
    def test_a_delivery_that_got_no_job_is_looked_at_again(self, client, follow_ups, server_id):
        get_settings_manager().set("media_servers", [_server("plex-a", "plex", previews=False)])
        query = f"?server_id={server_id}" if server_id else ""

        for _ in range(2):
            client.post(f"/api/webhooks/sonarr{query}", json=_sonarr(), headers=AUTH)

        assert [entry["status"] for entry in webhook_history.webhook_history] == ["ignored", "ignored"]

    def test_a_vendor_delivery_that_got_no_job_is_looked_at_again(self, follow_ups):
        get_settings_manager().set("media_servers", [_server("plex-a", "plex", previews=False)])

        results = [webhook_batching.create_vendor_webhook_job("plex", EPISODE) for _ in range(2)]

        assert results == ["", ""]

    def test_import_complete_queues_a_file_whose_own_event_failed(self, client, follow_ups):
        with patch.object(get_job_manager(), "create_job", side_effect=OSError("database is locked")):
            with pytest.raises(OSError):
                client.post("/api/webhooks/sonarr", json=_sonarr(), headers=AUTH)

        resp = client.post("/api/webhooks/sonarr", json=_import_complete(), headers=AUTH)

        assert resp.status_code == 202
        assert [job.config["webhook_paths"] for job in _jobs()] == [[EPISODE]]


class TestReplacedFile:
    """An upgrade written under the same name within the dedup window."""

    @pytest.mark.parametrize("url", ["sonarr", "incoming"])
    @pytest.mark.parametrize(("second_id", "jobs"), [(1, 1), (2, 2)])
    def test_only_a_new_file_id_gets_a_second_job(self, client, follow_ups, started, url, second_id, jobs):
        for file_id in (1, second_id):
            client.post(f"/api/webhooks/{url}", json=_sonarr(file_id), headers=AUTH)
            for key in list(webhook_batching._pending_batches):
                webhook_batching._execute_webhook_job(key)

        assert len(_jobs()) == jobs

    def test_radarr_upgrade_gets_a_job(self, client, follow_ups, started):
        for file_id in (7, 8):
            body = {
                "eventType": "Download",
                "movie": {"title": "Film"},
                "movieFile": {"id": file_id, "path": "/data/tv/f.mkv"},
            }
            client.post("/api/webhooks/radarr", json=body, headers=AUTH)
            _fire("radarr")

        assert len(_jobs()) == 2


class TestEarlyRefresh:
    def test_an_unknown_server_id_refreshes_whoever_owns_the_file(self, client, follow_ups):
        client.post("/api/webhooks/sonarr?server_id=deleted", json=_sonarr(), headers=AUTH)

        (call,) = webhook_batching._kick_early_scan.call_args_list
        assert call.args[1] is None

    def test_a_custom_webhook_sends_one_refresh_per_folder(self, client, follow_ups):
        paths = ["/data/tv/a/1.mkv", "/data/tv/a/2.mkv", "/data/tv/b/3.mkv"]

        client.post("/api/webhooks/custom", json={"file_paths": paths}, headers=AUTH)

        (call,) = webhook_batching._kick_early_scan.call_args_list
        assert (call.args[0], *call.args[3:]) == ("/data/tv/a/1.mkv", "/data/tv/b/3.mkv")


class TestStartFailure:
    def test_start_now_on_the_job_row_says_the_job_could_not_be_started(self, client, follow_ups, started):
        started.side_effect = RuntimeError("can't start new thread")
        client.post("/api/webhooks/sonarr", json=_sonarr(), headers=AUTH)
        (job,) = _jobs()

        resp = client.post(f"/api/jobs/{job.id}/fire-webhook-now", headers=AUTH)

        assert resp.status_code == 500
        assert resp.get_json()["error"] == "Couldn't start the job. Its log on the Dashboard says why."
        (job,) = _jobs()
        assert job.status == JobStatus.FAILED
        assert "can't start new thread" in job.error
        assert _history("error")[0]["job_id"] == job.id
        assert not any("started by you" in line for line in get_job_manager().get_logs(job.id))

    def test_start_now_on_the_job_row_says_so_in_the_job_log(self, client, follow_ups, started):
        client.post("/api/webhooks/sonarr", json=_sonarr(), headers=AUTH)
        (job,) = _jobs()

        resp = client.post(f"/api/jobs/{job.id}/fire-webhook-now", headers=AUTH)

        assert resp.status_code == 202
        assert any(
            line.endswith("Webhook batch started by you (Start now)") for line in get_job_manager().get_logs(job.id)
        )

    def test_a_vendor_job_that_cannot_start_is_failed(self, follow_ups, started):
        started.side_effect = RuntimeError("can't start new thread")
        job_id = webhook_batching.create_vendor_webhook_job("plex", EPISODE)

        webhook_batching._execute_webhook_job(f"vendor:{job_id}")

        assert get_job_manager().get_job(job_id).status == JobStatus.FAILED


class TestPreviewsPin:
    """A Jellyfin or Emby sender publishes to itself only; a Plex sender to every server that owns the file."""

    @pytest.mark.parametrize(
        ("source", "sender", "url_pin", "preview_job"),
        [
            ("jellyfin", "jellyfin", None, False),
            ("emby", "emby", None, False),
            ("plex", "plex-b", None, True),
            ("jellyfin", "jellyfin", "plex-a", True),
            ("plex", "plex-a", "plex-b", False),
        ],
    )
    def test_previews_off_on_the_sender_and_on_elsewhere(self, follow_ups, source, sender, url_pin, preview_job):
        get_settings_manager().set(
            "media_servers",
            [
                _server("plex-a", "plex"),
                _server("plex-b", "plex", previews=False),
                _server("jellyfin", "jellyfin", previews=False),
                _server("emby", "emby", previews=False),
            ],
        )

        webhook_batching.create_vendor_webhook_job(source, EPISODE, server_id=sender, server_id_filter=url_pin)

        assert bool(_jobs()) is preview_job


class TestPayloads:
    @pytest.mark.parametrize("url", ["custom", "radarr", "sonarr"])
    def test_a_payload_without_a_path_logs_its_shape_and_no_values(self, client, log_lines, url):
        body = {"eventType": "Download", "apiKey": "hunter2-secret", "user": {"name": "alice@example.org"}}

        client.post(f"/api/webhooks/{url}", json=body, headers=AUTH)

        logged = "".join(log_lines)
        assert "'apiKey': '<str[14]>'" in logged
        assert "hunter2" not in logged and "alice" not in logged

    @pytest.mark.parametrize(
        "body",
        [
            {"movie": {"folderPath": "/data/tv/X"}, "movieFile": {"relativePath": None}},
            {"series": {"path": "/data/tv/X"}, "episodeFile": {"relativePath": None}},
        ],
    )
    def test_a_null_relative_path_names_no_file(self, body):
        extract = webhook_arr._extract_radarr_file_path if "movie" in body else webhook_arr._extract_sonarr_file_path

        assert extract(body) == ""

    @pytest.mark.parametrize("url", ["/api/webhooks/incoming", "/api/webhooks/server/plex-a"])
    def test_a_plex_payload_sent_as_a_file_part_is_read(self, client, url):
        payload = json.dumps({"event": "media.play", "Server": {"uuid": "u"}}).encode()

        resp = client.post(
            url,
            data={"payload": (io.BytesIO(payload), "payload.json")},
            content_type="multipart/form-data",
            headers=AUTH,
        )

        assert resp.status_code == 202
