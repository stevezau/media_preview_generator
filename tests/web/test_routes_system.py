"""The system, log history, version and folder browsing APIs."""

# ruff: noqa: F811 - imported fixtures

import os
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.job_kinds import JOB_KINDS
from tests.helpers.plex_server import save_plex_server
from tests.helpers.routes_app import _api_headers, app, client  # noqa: F401 - fixtures

SHARED_FLASK_APP = True


MODULE_APP_ENV = {"CONFIG_DIR": "{config_dir}", "WEB_AUTH_TOKEN": "test-token-12345678", "WEB_PORT": "8099"}


MODULE_APP_SETTINGS = {"setup_complete": True}


MODULE_APP_AUTH_TOKEN = "test-token-12345678"


# The api blueprint is exempt from CSRF; tests of the forms turn it on themselves.
MODULE_APP_CONFIG = {"WTF_CSRF_ENABLED": False}


def _allow_dev_tmp_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """Exempt ``/dev`` from the folder-browse denylist for a single test.

    ``tmp_path`` lives under ``/dev/shm`` on this suite's RAM-backed temp root
    (see ``tests/conftest.py``), which would otherwise trip the ``/dev`` entry
    meant to keep real system dirs like ``/dev/sda`` out of the picker.
    ``test_browse_rejects_denylisted_paths`` still exercises the real,
    unpatched denylist.
    """
    from media_preview_generator.web.routes import api_system

    monkeypatch.setattr(api_system, "_BROWSE_DENYLIST", tuple(p for p in api_system._BROWSE_DENYLIST if p != "/dev"))


class TestSystemAPI:
    """Test /api/system/* endpoints."""

    @pytest.fixture(autouse=True)
    def _fresh_server_status_cache(self):
        """The media-server status is cached in the module for 30 seconds, across tests."""
        from media_preview_generator.web.routes import api_system

        def reset():
            with api_system._media_server_status_lock:
                api_system._media_server_status_cache.update(result=None, fetched_at=0.0)

        reset()
        yield
        reset()

    @pytest.mark.parametrize("kind", JOB_KINDS)
    def test_pending_status_matches_visible_stats_with_retry_children(self, client, kind):
        """Retry attempts belong to their visible head, while active work still appears in system status."""
        from media_preview_generator.web.jobs import get_job_manager

        manager = get_job_manager()
        manager.create_job(kind=kind)
        head = manager.create_job(kind=kind, config={"is_retry": True, "is_retry_chain": True})
        manager.create_job(kind=kind, config={"is_retry": True, "parent_job_id": head.id})
        running = manager.create_job(kind=kind, config={"is_retry": True, "parent_job_id": head.id})
        manager.start_job(running.id)

        with patch("media_preview_generator.gpu.detect.detect_all_gpus", return_value=[]):
            response = client.get("/api/system/status", headers=_api_headers())
        stats = client.get("/api/jobs/stats", headers=_api_headers())

        assert response.status_code == stats.status_code == 200
        assert response.get_json()["pending_jobs"] == stats.get_json()["pending"] == 2
        assert response.get_json()["running_job"]["id"] == running.id

    def test_get_system_status(self, client):
        with patch("media_preview_generator.gpu.detect.detect_all_gpus", return_value=[]):
            resp = client.get("/api/system/status", headers=_api_headers())
        assert resp.status_code == 200
        data = resp.get_json()
        # Empty GPU list flows through unchanged; running_job + pending_jobs
        # populated from the (empty) job manager so the dashboard renders 0/none.
        assert data["gpus"] == []
        assert data["running_job"] is None
        assert data["pending_jobs"] == 0

    @pytest.mark.parametrize("url", ["/api/system/status", "/api/system/rescan-gpus"])
    def test_a_failed_gpu_check_says_so_instead_of_only_finding_none(self, client, url):
        failing = RuntimeError("libcuda.so.1 is missing")
        with patch("media_preview_generator.gpu.detect.detect_all_gpus", side_effect=failing):
            send = client.post if url.endswith("rescan-gpus") else client.get
            resp = send(url, headers=_api_headers())

        data = resp.get_json()
        assert (resp.status_code, data["gpus"], data["gpu_check_unfinished"]) == (200, [], "")
        assert data["gpu_check_error"] == (
            "The GPU check failed: RuntimeError: libcuda.so.1 is missing. The Logs page has the details. "
            "Use Rescan GPUs to try again."
        )

    @pytest.mark.parametrize("finish", ["/api/setup/complete", "/api/setup/skip"])
    def test_what_the_wizard_offers_is_gone_once_setup_is_finished(self, client, finish):
        """A folder mapping or excluded path the user removed from a server must not come back from the seeds."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        seeds = {
            "plex_config_folder": "/seeded/plex",
            "plex_verify_ssl": False,
            "path_mappings": [{"plex_prefix": "/media", "local_prefix": "/mnt"}],
            "exclude_paths": [{"value": "/mnt/skip", "type": "path"}],
        }
        settings = get_settings_manager()
        settings.apply_changes(updates={**seeds, "setup_complete": False, "setup_step": 1})
        unfinished = client.get("/api/settings", headers=_api_headers()).get_json()
        assert {key: unfinished[key] for key in seeds} == seeds

        assert client.post(finish, headers=_api_headers()).status_code == 200

        assert [key for key in seeds if settings.get(key) is not None] == []
        settings.apply_changes(updates=seeds)
        finished = client.get("/api/settings", headers=_api_headers()).get_json()
        assert {key: finished[key] for key in seeds} == {
            "plex_config_folder": "/plex",
            "plex_verify_ssl": True,
            "path_mappings": [],
            "exclude_paths": [],
        }

    def test_get_config(self, client):
        save_plex_server("http://plex.example:32400", "secret-tok", verify_ssl=False, config_folder="/config/plex")

        with patch("media_preview_generator.config.load_config", return_value=None):
            resp = client.get("/api/system/config", headers=_api_headers())
        assert resp.status_code == 200
        data = resp.get_json()
        # Endpoint must echo settings + mask the token; key presence alone
        # would let a regression that returns "" for everything pass silently.
        assert data["plex_url"] == "http://plex.example:32400"
        assert data["plex_token"] == "****"
        assert data["plex_config_folder"] == "/config/plex"
        assert data["plex_verify_ssl"] is False
        assert isinstance(data["gpu_threads"], int)
        assert isinstance(data["cpu_threads"], int)
        assert "config_error" in data

    @pytest.mark.parametrize("on_node", [True, False], ids=["on-a-node", "none-anywhere"])
    def test_the_no_workers_warning_counts_workers_on_nodes(self, client, on_node):
        from media_preview_generator.web.settings_manager import get_settings_manager

        member = {"id": "g", "resource": "gpu", "device": "cuda:0", "count": 2, "node": "nuc1"}
        group = {
            "id": "n",
            "name": "NUC",
            "enabled": True,
            "availability": {"mode": "always", "windows": []},
            "members": [{**member, "job_types": ["previews"]}],
        }
        node = {"id": "nuc1", "node_uid": None, "name": "NUC", "url": "http://nuc:9494", "key": "k", "enabled": True,
                "path_mappings": [], "added_at": "2026-10-15T00:00:00+00:00"}  # fmt: skip
        get_settings_manager().apply_changes(updates={"nodes": [node], "worker_groups": [group] if on_node else []})
        # What load_config() returns for that setup: this app's own totals are 0.
        loaded = SimpleNamespace(
            plex_url="http://plex:32400", plex_token="t", plex_config_folder="/plex", plex_verify_ssl=True,
            thumbnail_interval=5,
            thumbnail_quality=4, regenerate_thumbnails=False, gpu_config=[], gpu_threads=0, cpu_threads=0,
            ffmpeg_threads=2, log_level="INFO",
        )  # fmt: skip

        with patch("media_preview_generator.config.get_cached_config", return_value=loaded):
            body = client.get("/api/system/config", headers=_api_headers()).get_json()

        assert "error" not in body
        assert ("config_warning" in body) is not on_node

    def test_media_servers_status_empty_when_unconfigured(self, client):
        resp = client.get("/api/system/media-servers", headers=_api_headers())

        assert resp.status_code == 200
        body = resp.get_json()
        assert body["servers"] == []
        assert body["cached"] is False
        assert body["ttl"] == 30

    def test_media_servers_status_summarises_each_entry(self, client):
        from media_preview_generator.servers import ConnectionResult
        from media_preview_generator.web.settings_manager import get_settings_manager

        get_settings_manager().set(
            "media_servers",
            [
                {
                    "id": "p1",
                    "name": "Home Plex",
                    "type": "plex",
                    "url": "http://plex:32400",
                    "enabled": True,
                    "auth": {"method": "token", "token": "abc"},
                },
                {
                    "id": "e1",
                    "name": "Living Room Emby",
                    "type": "emby",
                    "url": "http://emby:8096",
                    "enabled": False,
                    "auth": {"method": "api_key", "api_key": "k"},
                },
            ],
        )
        live = MagicMock()
        live.test_connection.return_value = ConnectionResult(ok=True, server_id="srv-uuid-1")

        with patch("media_preview_generator.servers.registry.ServerRegistry.build_server", return_value=live):
            resp = client.get("/api/system/media-servers", headers=_api_headers())

        assert resp.status_code == 200
        body = resp.get_json()
        assert len(body["servers"]) == 2
        plex_row = next(s for s in body["servers"] if s["id"] == "p1")
        emby_row = next(s for s in body["servers"] if s["id"] == "e1")
        assert plex_row["status"] == "connected"
        assert plex_row["server_id"] == "srv-uuid-1"
        assert emby_row["status"] == "disabled"
        # Disabled servers don't get probed.
        live.test_connection.assert_called_once()

    def test_media_servers_status_uses_30s_cache(self, client):
        from media_preview_generator.web.routes import api_system
        from media_preview_generator.web.settings_manager import get_settings_manager

        entries = [{"id": "p1", "name": "X", "type": "plex"}]
        get_settings_manager().set("media_servers", entries)
        with api_system._media_server_status_lock:
            api_system._media_server_status_cache.update(
                result=[{"id": "p1", "status": "connected", "name": "X", "type": "plex"}],
                entries=entries,
                fetched_at=time.time(),
            )

        body = client.get("/api/system/media-servers", headers=_api_headers()).get_json()

        assert body["cached"] is True
        assert body["servers"][0]["id"] == "p1"

    def test_a_server_added_renamed_or_deleted_shows_at_once(self, client):
        from media_preview_generator.web.settings_manager import get_settings_manager

        def rows() -> list[str]:
            body = client.get("/api/system/media-servers", headers=_api_headers()).get_json()
            return [row["name"] for row in body["servers"]]

        def save(*names: str) -> None:
            get_settings_manager().set(
                "media_servers",
                [{"id": "e1", "name": name, "type": "emby", "enabled": False} for name in names],
            )

        save()
        assert rows() == []
        save("Added")
        assert rows() == ["Added"]
        save("Renamed")
        assert rows() == ["Renamed"]
        save()
        assert rows() == []

    @pytest.mark.parametrize(
        ("auth_rejected", "message", "status"),
        [
            (True, "Emby rejected the access token", "unauthorised"),
            # The port and the host hold "401" and "403": only the failure kind says the sign-in was refused.
            (False, "Couldn't connect to Emby at http://nas403:4010: refused", "unreachable"),
        ],
        ids=["token-refused", "offline-on-port-4010"],
    )
    def test_media_servers_status_reads_the_failure_kind(self, client, auth_rejected, message, status):
        from media_preview_generator.servers import ConnectionResult
        from media_preview_generator.web.settings_manager import get_settings_manager

        get_settings_manager().set(
            "media_servers",
            [
                {
                    "id": "e1",
                    "name": "Emby",
                    "type": "emby",
                    "url": "http://nas403:4010",
                    "enabled": True,
                    "auth": {"method": "api_key", "api_key": "bad"},
                }
            ],
        )
        live = MagicMock()
        live.test_connection.return_value = ConnectionResult(ok=False, message=message, auth_rejected=auth_rejected)

        with patch("media_preview_generator.servers.registry.ServerRegistry.build_server", return_value=live):
            resp = client.get("/api/system/media-servers", headers=_api_headers())

        row = resp.get_json()["servers"][0]
        assert row["status"] == status, row
        assert row["error"] == message


class TestLogHistoryAPI:
    """Test /api/logs/history endpoint.

    Each test patches get_app_log_path to an isolated file so results
    are not polluted by the app's own startup logs.
    """

    def _write_log(self, path, entries):
        """Write JSONL entries to the given path."""
        import json as _json

        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            for e in entries:
                f.write(_json.dumps(e) + "\n")

    def test_log_history_requires_auth(self, client):
        # @setup_or_auth_required returns 401 (Unauthorized) — not 403 — when
        # setup is complete and no token is supplied. Pin to the actual code so
        # we don't silently accept a regression flipping to 403 (Forbidden) which
        # implies a different auth model (token present but insufficient).
        resp = client.get("/api/logs/history")
        assert resp.status_code == 401

    def test_log_history_empty_when_no_file(self, app, authed_client, tmp_path):
        fake = str(tmp_path / "nonexistent" / "app.log")
        with patch(
            "media_preview_generator.web.routes.api_system.get_app_log_path",
            return_value=fake,
        ):
            resp = authed_client.get("/api/logs/history", headers=_api_headers())
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["lines"] == []
        assert data["has_more"] is False

    def test_log_history_returns_entries(self, app, authed_client, tmp_path):
        fake = str(tmp_path / "logs" / "app.log")
        entries = [
            {
                "ts": "2026-03-22 09:10:18.100",
                "level": "INFO",
                "msg": "first",
                "mod": "a",
                "func": "f",
                "line": 1,
            },
            {
                "ts": "2026-03-22 09:10:18.200",
                "level": "WARNING",
                "msg": "second",
                "mod": "b",
                "func": "g",
                "line": 2,
            },
            {
                "ts": "2026-03-22 09:10:18.300",
                "level": "ERROR",
                "msg": "third",
                "mod": "c",
                "func": "h",
                "line": 3,
            },
        ]
        self._write_log(fake, entries)

        with patch(
            "media_preview_generator.web.routes.api_system.get_app_log_path",
            return_value=fake,
        ):
            resp = authed_client.get("/api/logs/history", headers=_api_headers())
        data = resp.get_json()
        assert len(data["lines"]) == 3
        assert data["lines"][0]["msg"] == "first"
        assert data["lines"][2]["msg"] == "third"
        # The Logs page shows level, module, function and line for each entry.
        first = data["lines"][0]
        assert first["level"] == "INFO"
        assert first["mod"] == "a"
        assert first["func"] == "f"
        assert first["line"] == 1
        # And spot-check the WARNING-level middle entry too.
        assert data["lines"][1]["level"] == "WARNING"
        assert data["lines"][1]["mod"] == "b"

    def test_log_history_level_filter(self, app, authed_client, tmp_path):
        fake = str(tmp_path / "logs" / "app.log")
        entries = [
            {
                "ts": "2026-03-22 09:10:18.100",
                "level": "DEBUG",
                "msg": "debug",
                "mod": "a",
                "func": "f",
                "line": 1,
            },
            {
                "ts": "2026-03-22 09:10:18.200",
                "level": "INFO",
                "msg": "info",
                "mod": "a",
                "func": "f",
                "line": 2,
            },
            {
                "ts": "2026-03-22 09:10:18.300",
                "level": "ERROR",
                "msg": "error",
                "mod": "a",
                "func": "f",
                "line": 3,
            },
        ]
        self._write_log(fake, entries)

        with patch(
            "media_preview_generator.web.routes.api_system.get_app_log_path",
            return_value=fake,
        ):
            resp = authed_client.get("/api/logs/history?level=WARNING", headers=_api_headers())
        data = resp.get_json()
        assert len(data["lines"]) == 1
        assert data["lines"][0]["msg"] == "error"

    def test_log_history_before_cursor(self, app, authed_client, tmp_path):
        fake = str(tmp_path / "logs" / "app.log")
        entries = [
            {
                "ts": "2026-03-22 09:10:18.100",
                "level": "INFO",
                "msg": "old",
                "mod": "a",
                "func": "f",
                "line": 1,
            },
            {
                "ts": "2026-03-22 09:10:18.200",
                "level": "INFO",
                "msg": "mid",
                "mod": "a",
                "func": "f",
                "line": 2,
            },
            {
                "ts": "2026-03-22 09:10:18.300",
                "level": "INFO",
                "msg": "new",
                "mod": "a",
                "func": "f",
                "line": 3,
            },
        ]
        self._write_log(fake, entries)

        with patch(
            "media_preview_generator.web.routes.api_system.get_app_log_path",
            return_value=fake,
        ):
            resp = authed_client.get(
                "/api/logs/history?before=2026-03-22 09:10:18.200",
                headers=_api_headers(),
            )
        data = resp.get_json()
        assert len(data["lines"]) == 1
        assert data["lines"][0]["msg"] == "old"

    def test_log_history_rejects_malformed_before_cursor(self, app, authed_client, tmp_path):
        """Timestamps are compared as text, so a bogus ``before`` would silently filter out every entry."""
        fake = str(tmp_path / "logs" / "app.log")
        self._write_log(fake, [{"ts": "2026-03-22 09:10:18.100", "level": "INFO", "msg": "x"}])
        with patch(
            "media_preview_generator.web.routes.api_system.get_app_log_path",
            return_value=fake,
        ):
            resp = authed_client.get("/api/logs/history?before=tomorrow", headers=_api_headers())
        assert resp.status_code == 400
        assert "before" in resp.get_json()["error"].lower()

    def test_log_history_limit(self, app, authed_client, tmp_path):
        fake = str(tmp_path / "logs" / "app.log")
        entries = [
            {
                "ts": f"2026-03-22 09:10:18.{i:03d}",
                "level": "INFO",
                "msg": f"line{i}",
                "mod": "a",
                "func": "f",
                "line": i,
            }
            for i in range(20)
        ]
        self._write_log(fake, entries)

        with patch(
            "media_preview_generator.web.routes.api_system.get_app_log_path",
            return_value=fake,
        ):
            resp = authed_client.get("/api/logs/history?limit=5", headers=_api_headers())
        data = resp.get_json()
        assert len(data["lines"]) == 5
        assert data["lines"][-1]["msg"] == "line19"
        # 20 entries on disk and limit=5: has_more is what offers the "older logs" button.
        assert data["has_more"] is True, data

    @staticmethod
    def _entry(second, level="INFO"):
        return {"ts": f"2026-03-22 09:10:{second:02d}.000", "level": level, "msg": f"line{second}"}

    def _write_rotated(self, tmp_path):
        """app.log plus two rotated files, the older one compressed: seconds 1-9, newest in app.log."""
        import gzip as _gzip
        import json as _json

        live = str(tmp_path / "logs" / "app.log")
        self._write_log(live, [self._entry(7), self._entry(8), self._entry(9)])
        newer = str(tmp_path / "logs" / "app.2026-03-22_09-10-06_000000.log")
        self._write_log(newer, [self._entry(4), self._entry(5, "ERROR"), self._entry(6)])
        with _gzip.open(tmp_path / "logs" / "app.2026-03-22_09-10-03_000000.log.gz", "wt") as f:
            for second in (1, 2, 3):
                f.write(_json.dumps(self._entry(second, "ERROR" if second == 2 else "INFO")) + "\n")
        return live

    def _page_back(self, client, path, query):
        pages, before = [], ""
        with patch("media_preview_generator.web.routes.api_system.get_app_log_path", return_value=path):
            while True:
                data = client.get(
                    "/api/logs/history", headers=_api_headers(), query_string={**query, "before": before}
                ).get_json()
                pages.append(([line["msg"] for line in data["lines"]], data["has_more"]))
                if not data["has_more"]:
                    return pages
                before = data["oldest_ts"]

    def test_log_history_pages_back_through_rotated_files(self, app, authed_client, tmp_path):
        live = self._write_rotated(tmp_path)

        assert self._page_back(authed_client, live, {"limit": 4}) == [
            (["line6", "line7", "line8", "line9"], True),
            (["line2", "line3", "line4", "line5"], True),
            (["line1"], False),
        ]

    def test_log_history_finds_matching_lines_older_than_app_log(self, app, authed_client, tmp_path):
        live = self._write_rotated(tmp_path)

        assert self._page_back(authed_client, live, {"limit": 1, "level": "ERROR"}) == [
            (["line5"], True),
            (["line2"], False),
        ]

    def test_log_history_keeps_one_timestamp_together_in_a_rotated_file(self, app, authed_client, tmp_path):
        import gzip as _gzip
        import json as _json

        live = str(tmp_path / "logs" / "app.log")
        self._write_log(live, [self._entry(9)])
        rows = [self._entry(1), *[{**self._entry(2), "msg": f"same{i}"} for i in range(3)]]
        with _gzip.open(tmp_path / "logs" / "app.2026-03-22_09-10-03_000000.log.gz", "wt") as f:
            f.writelines(_json.dumps(row) + "\n" for row in rows)

        assert self._page_back(authed_client, live, {"limit": 2}) == [
            (["same0", "same1", "same2", "line9"], True),
            (["line1"], False),
        ]


class TestGetVersionInfo:
    """Test read_version_info() install-type detection and TTL caching."""

    @pytest.fixture(autouse=True)
    def _reset_version_cache(self):
        """Reset module-level version cache around every test."""
        from media_preview_generator.web import system_info

        system_info.version_cache["result"] = None
        system_info.version_cache["fetched_at"] = 0.0
        yield
        system_info.version_cache["result"] = None
        system_info.version_cache["fetched_at"] = 0.0

    def test_local_docker_when_git_env_is_unknown(self, monkeypatch):
        """GIT_BRANCH=unknown + GIT_SHA=unknown → local_docker install_type."""
        monkeypatch.setenv("GIT_BRANCH", "unknown")
        monkeypatch.setenv("GIT_SHA", "unknown")
        monkeypatch.setattr(
            "media_preview_generator.web.version_check.get_latest_github_release",
            lambda: "3.4.1",
        )

        from media_preview_generator.web.system_info import read_version_info

        result = read_version_info()

        assert result["install_type"] == "local_docker"
        assert result["current_version"] == "local build"
        assert result["latest_version"] == "3.4.1"
        assert result["update_available"] is False

    def test_docker_release_with_update_available(self, monkeypatch):
        """GIT_BRANCH=3.4.0 + newer release on GitHub → update_available=True."""
        monkeypatch.setenv("GIT_BRANCH", "3.4.0")
        monkeypatch.setenv("GIT_SHA", "abc1234")
        monkeypatch.setattr(
            "media_preview_generator.web.version_check.get_latest_github_release",
            lambda: "3.4.1",
        )

        from media_preview_generator.web.system_info import read_version_info

        result = read_version_info()

        assert result["install_type"] == "docker"
        assert result["current_version"] == "3.4.0"
        assert result["latest_version"] == "3.4.1"
        assert result["update_available"] is True

    def test_docker_release_no_update_when_current_is_latest(self, monkeypatch):
        """GIT_BRANCH equal to latest release → update_available=False."""
        monkeypatch.setenv("GIT_BRANCH", "3.4.1")
        monkeypatch.setenv("GIT_SHA", "def5678")
        monkeypatch.setattr(
            "media_preview_generator.web.version_check.get_latest_github_release",
            lambda: "3.4.1",
        )

        from media_preview_generator.web.system_info import read_version_info

        result = read_version_info()

        assert result["install_type"] == "docker"
        assert result["update_available"] is False
        assert result["current_version"] == "3.4.1"

    def test_dev_docker_when_branch_is_not_a_version(self, monkeypatch):
        """Non-version GIT_BRANCH + GIT_SHA → dev_docker, update when head differs."""
        monkeypatch.setenv("GIT_BRANCH", "dev")
        monkeypatch.setenv("GIT_SHA", "abc1234")
        monkeypatch.setattr(
            "media_preview_generator.web.version_check.get_branch_head_sha",
            lambda _branch: "def5678901",
        )

        from media_preview_generator.web.system_info import read_version_info

        result = read_version_info()

        assert result["install_type"] == "dev_docker"
        assert result["current_version"] == "dev@abc1234"
        assert result["update_available"] is True

    def test_dev_docker_no_update_when_sha_matches_head(self, monkeypatch):
        """dev branch + current SHA is a prefix of head SHA → update_available=False."""
        monkeypatch.setenv("GIT_BRANCH", "dev")
        monkeypatch.setenv("GIT_SHA", "abc1234")
        # head starts with git_sha → already at HEAD
        monkeypatch.setattr(
            "media_preview_generator.web.version_check.get_branch_head_sha",
            lambda _branch: "abc1234567890",
        )

        from media_preview_generator.web.system_info import read_version_info

        result = read_version_info()

        assert result["install_type"] == "dev_docker"
        assert result["update_available"] is False
        assert result["current_version"] == "dev@abc1234"

    def test_dev_docker_when_branch_is_main(self, monkeypatch):
        """GIT_BRANCH=main routes through dev_docker, same as other non-version branches."""
        monkeypatch.setenv("GIT_BRANCH", "main")
        monkeypatch.setenv("GIT_SHA", "4078c5d")
        asked: list[str] = []

        def _branch_head(branch: str) -> str:
            asked.append(branch)
            return "ed07876fedcba"

        monkeypatch.setattr("media_preview_generator.web.version_check.get_branch_head_sha", _branch_head)

        from media_preview_generator.web.system_info import read_version_info

        result = read_version_info()

        assert result["install_type"] == "dev_docker"
        assert asked == ["main"]
        assert result["current_version"] == "main@4078c5d"
        assert result["latest_version"] == "main@ed07876"
        assert result["update_available"] is True

    def test_pr_build_when_branch_starts_with_pr(self, monkeypatch):
        """GIT_BRANCH=pr-123 routes through pr_build: PR-123 vs latest release, no update banner."""
        monkeypatch.setenv("GIT_BRANCH", "pr-123")
        monkeypatch.setenv("GIT_SHA", "abc1234")
        monkeypatch.setattr(
            "media_preview_generator.web.version_check.get_latest_github_release",
            lambda: "3.7.2",
        )

        branch_head_calls: list[str] = []

        def _unexpected_branch_head(branch: str) -> str | None:
            branch_head_calls.append(branch)
            return None

        monkeypatch.setattr(
            "media_preview_generator.web.version_check.get_branch_head_sha",
            _unexpected_branch_head,
        )

        from media_preview_generator.web.system_info import read_version_info

        result = read_version_info()

        assert result["install_type"] == "pr_build"
        assert result["current_version"] == "PR-123"
        assert result["latest_version"] == "3.7.2"
        assert result["update_available"] is False
        assert branch_head_calls == []

    def test_source_install_when_no_git_env(self, monkeypatch):
        """No GIT_BRANCH/GIT_SHA + not a docker env → source install_type."""
        monkeypatch.delenv("GIT_BRANCH", raising=False)
        monkeypatch.delenv("GIT_SHA", raising=False)
        monkeypatch.setattr(
            "media_preview_generator.utils.is_docker_environment",
            lambda: False,
        )
        monkeypatch.setattr(
            "media_preview_generator.web.version_check.get_current_version",
            lambda: "3.4.0",
        )
        monkeypatch.setattr(
            "media_preview_generator.web.version_check.get_latest_github_release",
            lambda: "3.4.1",
        )

        from media_preview_generator.web.system_info import read_version_info

        result = read_version_info()

        assert result["install_type"] == "source"
        assert result["current_version"] == "3.4.0"
        assert result["update_available"] is True

    def test_cache_hit_returns_memoized_result(self, monkeypatch):
        """Second call within TTL returns cached result without re-invoking helpers."""
        monkeypatch.setenv("GIT_BRANCH", "unknown")
        monkeypatch.setenv("GIT_SHA", "unknown")

        call_count = [0]

        def counting_release():
            call_count[0] += 1
            return "3.4.1"

        monkeypatch.setattr(
            "media_preview_generator.web.version_check.get_latest_github_release",
            counting_release,
        )

        from media_preview_generator.web.system_info import read_version_info

        first = read_version_info()
        second = read_version_info()

        assert first == second
        assert call_count[0] == 1


class TestFolderBrowse:
    """Verify /api/system/browse safety + behaviour."""

    def test_browse_lists_subdirectories(self, client, tmp_path, monkeypatch):
        _allow_dev_tmp_path(monkeypatch)
        # Use a private subdir so the test fixture's "config/" sibling
        # (created by the autouse temp-config fixture) doesn't pollute results.
        sandbox = tmp_path / "browse_sandbox"
        sandbox.mkdir()
        (sandbox / "movies").mkdir()
        (sandbox / "tv").mkdir()
        (sandbox / "readme.txt").write_text("ignored")

        resp = client.get(
            f"/api/system/browse?path={sandbox}",
            headers=_api_headers(),
        )
        assert resp.status_code == 200
        body = resp.get_json()
        names = {e["name"] for e in body["entries"]}
        assert names == {"movies", "tv"}  # files filtered out

    def test_browse_hides_dot_dirs_by_default(self, client, tmp_path, monkeypatch):
        _allow_dev_tmp_path(monkeypatch)
        sandbox = tmp_path / "dot_sandbox"
        sandbox.mkdir()
        (sandbox / ".secret").mkdir()
        (sandbox / "public").mkdir()

        resp = client.get(
            f"/api/system/browse?path={sandbox}",
            headers=_api_headers(),
        )
        assert {e["name"] for e in resp.get_json()["entries"]} == {"public"}

        resp = client.get(
            f"/api/system/browse?path={sandbox}&show_hidden=1",
            headers=_api_headers(),
        )
        assert {e["name"] for e in resp.get_json()["entries"]} == {".secret", "public"}

    def test_browse_includes_video_files_when_requested(self, client, tmp_path, monkeypatch):
        """``include_files=1`` (Manual Generation picker) surfaces video files
        alongside dirs and tags every entry with ``is_dir``. Non-video files
        (.nfo/.srt/artwork) stay filtered so the picker isn't drowned.
        """
        _allow_dev_tmp_path(monkeypatch)
        sandbox = tmp_path / "file_sandbox"
        sandbox.mkdir()
        (sandbox / "Season 01").mkdir()
        (sandbox / "episode.mkv").write_text("v")
        (sandbox / "movie.mp4").write_text("v")
        (sandbox / "disc.M2TS").write_text("v")
        (sandbox / "poster.jpg").write_text("art")
        (sandbox / "subtitles.srt").write_text("sub")

        # Default: files omitted entirely.
        resp = client.get(f"/api/system/browse?path={sandbox}", headers=_api_headers())
        assert {e["name"] for e in resp.get_json()["entries"]} == {"Season 01"}

        # include_files=1: dirs + video files only, each carrying is_dir.
        resp = client.get(f"/api/system/browse?path={sandbox}&include_files=1", headers=_api_headers())
        assert resp.status_code == 200
        entries = resp.get_json()["entries"]
        by_name = {e["name"]: e for e in entries}
        assert set(by_name) == {"Season 01", "episode.mkv", "movie.mp4", "disc.M2TS"}
        assert by_name["Season 01"]["is_dir"] is True
        assert by_name["episode.mkv"]["is_dir"] is False
        # Directories sort before files.
        assert entries[0]["name"] == "Season 01"

    def test_browse_rejects_relative_paths(self, client):
        resp = client.get("/api/system/browse?path=relative/dir", headers=_api_headers())
        assert resp.status_code == 400
        assert "absolute" in resp.get_json()["error"].lower()

    def test_browse_rejects_denylisted_paths(self, client):
        """System and credential folders are refused even with a valid token. /home stays open: libraries live there.

        Written out rather than read from the route's list, so that a removed entry fails here.
        """
        for path in ("/proc", "/sys", "/dev", "/run", "/var/run", "/var/log", "/boot", "/etc", "/root"):
            resp = client.get(f"/api/system/browse?path={path}", headers=_api_headers())
            assert resp.status_code == 403, f"{path} returned {resp.status_code}"

    def test_browse_listing_leaves_denied_folders_out(self, client):
        resp = client.get("/api/system/browse?path=/", headers=_api_headers())

        assert resp.status_code == 200
        names = {e["name"] for e in resp.get_json()["entries"]}
        assert "usr" in names
        assert not names & {"proc", "sys", "dev", "run", "boot", "etc", "root"}, names

    def test_browse_404_on_missing_path(self, client):
        resp = client.get(
            "/api/system/browse?path=/nonexistent/path/zzz",
            headers=_api_headers(),
        )
        assert resp.status_code == 404
        # Pin reason — bare 404 collides with the denylist branch (403).
        body = resp.get_json()
        assert body["error"] == "Folder not found"
        assert body["entries"] == []


class TestStarCardAnswered:
    """POST /api/system/star-card/answered"""

    def test_stores_the_answer(self, client):
        from media_preview_generator.web.settings_manager import get_settings_manager

        response = client.post("/api/system/star-card/answered", headers=_api_headers())

        assert response.status_code == 200
        assert response.get_json() == {"ok": True}
        assert get_settings_manager().get("star_card_answered") is True

    @pytest.mark.parametrize("setup_complete", [True, False])
    def test_needs_sign_in(self, client, setup_complete):
        from media_preview_generator.web.settings_manager import get_settings_manager

        get_settings_manager().set("setup_complete", setup_complete)

        response = client.post("/api/system/star-card/answered")

        assert response.status_code == 401
        assert get_settings_manager().get("star_card_answered") is None
