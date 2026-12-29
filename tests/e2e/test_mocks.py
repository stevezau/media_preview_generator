"""The shared e2e mocks answer as the real API does.

Not a browser test: a stand-in for Playwright's ``Page`` runs the handlers a mock registers, and the same request goes
to the real Flask routes. It carries no ``e2e`` marker, so the unit shards run it, and a mock that drifts fails there.
"""

from __future__ import annotations

import copy
import inspect
import io
import json
import re
import zipfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import pytest
from flask import Flask
from flask.testing import FlaskClient

from media_preview_generator.servers._mediabrowser_auth import MediaBrowserAuthResult
from media_preview_generator.servers.base import ConnectionResult, Library
from media_preview_generator.servers.emby import EmbyServer
from media_preview_generator.servers.jellyfin_auth import QuickConnectInitiation
from media_preview_generator.web.jobs import get_job_manager
from media_preview_generator.web.settings_manager import get_settings_manager
from media_preview_generator.worker_groups import MAX_CPU_WORKERS, MAX_GPU_WORKERS
from tests.conftest import write_bif
from tests.helpers.sign_in import sign_in

from . import _inspector_fixtures as fx
from . import _mocks


@dataclass
class _Request:
    method: str
    url: str
    post_data_json: Any = None
    headers: dict[str, str] = field(default_factory=dict)
    post_data_buffer: bytes | None = None


@dataclass
class _Route:
    """One request on its way through the handlers, and what the last one did with it."""

    request: _Request
    answer: tuple[int, Any] | None = None
    fell_back: bool = False

    def fulfill(
        self, *, status: int = 200, content_type: str = "", body: str | bytes | None = None, json: Any = None
    ) -> None:
        self.answer = (status, _parse(body) if isinstance(body, str) else json)

    def fallback(self) -> None:
        self.fell_back = True

    def continue_(self) -> None:
        """Sent to the network: no other handler sees the request."""


def _parse(body: str) -> Any:
    return json.loads(body)


@dataclass
class _Page:
    """Runs handlers in Playwright's order: the newest matching one, then an older one only after ``fallback()``."""

    routes: list[tuple[re.Pattern[str], Callable[[Any], None]]] = field(default_factory=list)

    def route(self, url: str | re.Pattern[str], handler: Callable[[Any], None]) -> None:
        if isinstance(url, str):
            url = re.compile(re.escape(url).replace(r"\*\*", ".*").replace(r"\*", "[^/]*"))
        self.routes.append((url, handler))

    def add_init_script(self, script: str) -> None:
        """No page scripts run here."""

    def request(self, method: str, path: str, body: Any = None) -> tuple[int, Any] | None:
        """The mocked status and JSON, or None when the request would reach the real app."""
        url = f"http://localhost:8080{path}"
        for pattern, handler in reversed(self.routes):
            if not pattern.fullmatch(url):
                continue
            route = _Route(_Request(method, url, body))
            handler(route)
            if not route.fell_back:
                return route.answer
        return None


@dataclass(frozen=True)
class _Contract:
    """A mock, the request it answers, and what else that request needs to succeed on the real app."""

    install: Callable[[Any], Any]
    method: str
    path: str
    body: dict | None = None
    # The mock holds only some of a long record's fields: it may leave some out, never invent one.
    partial: bool = False


_NEW_TOKEN = {"token": "a-brand-new-token", "confirm_token": "a-brand-new-token"}
_SHORT_TOKEN = {"token": "short", "confirm_token": "short"}
_EMBY = {
    "type": "emby",
    "name": "Emby Test",
    "url": "http://emby.invalid:8096",
    "auth": {"method": "api_key", "api_key": "k"},
}
_SIGN_IN = {"url": _EMBY["url"], "username": "admin", "password": "pw"}
_QUICK_CONNECT = {"url": "http://jellyfin.invalid:8096", "secret": "qc-secret"}
_QUICK_CONNECT_PATH = "/api/servers/auth/jellyfin/quick-connect"
_BACKUP = "settings.json.20260101-100000.bak"

CONTRACTS = [
    _Contract(_mocks.mock_plex_libraries, "POST", "/api/plex/libraries", {"url": "http://plex.invalid", "token": "t"}),
    _Contract(_mocks.mock_plex_test, "POST", "/api/plex/test", {"url": "http://plex.invalid", "token": "t"}),
    _Contract(_mocks.mock_servers_list, "GET", "/api/servers"),
    _Contract(_mocks.capture_servers_save, "POST", "/api/servers", _EMBY, partial=True),
    _Contract(_mocks.mock_servers_test_connection, "POST", "/api/servers/test-connection", _EMBY),
    _Contract(_mocks.mock_emby_password_auth, "POST", "/api/servers/auth/emby/password", _SIGN_IN),
    _Contract(_mocks.mock_jellyfin_quick_connect, "POST", f"{_QUICK_CONNECT_PATH}/initiate", _QUICK_CONNECT),
    _Contract(_mocks.mock_jellyfin_quick_connect, "POST", f"{_QUICK_CONNECT_PATH}/poll", _QUICK_CONNECT),
    _Contract(_mocks.mock_jellyfin_quick_connect, "POST", f"{_QUICK_CONNECT_PATH}/exchange", _QUICK_CONNECT),
    _Contract(_mocks.mock_server_connection_probe, "POST", "/api/servers/emby-1/test-connection", {}),
    _Contract(_mocks.mock_server_previews_readiness, "GET", "/api/servers/emby-1/previews-readiness"),
    _Contract(_mocks.mock_servers_refresh_libraries, "POST", "/api/servers/emby-1/refresh-libraries", {}),
    _Contract(_mocks.mock_check_files, "POST", "/api/servers/emby-1/check-files", {}),
    _Contract(_mocks.mock_setup_workers, "POST", "/api/setup/workers", {}),
    _Contract(_mocks.mock_readiness, "GET", "/api/servers/emby-1/previews-readiness", partial=True),
    _Contract(_mocks.mock_setup_complete, "POST", "/api/setup/complete", {}),
    _Contract(_mocks.mock_setup_status, "GET", "/api/setup/status"),
    _Contract(_mocks.mock_setup_state, "GET", "/api/setup/state"),
    _Contract(_mocks.mock_setup_state, "POST", "/api/setup/state", {"step": 2, "data": {}}),
    _Contract(_mocks.mock_setup_skip, "POST", "/api/setup/skip", {}),
    _Contract(_mocks.mock_settings_get, "GET", "/api/settings", partial=True),
    _Contract(_mocks.capture_settings_save, "POST", "/api/settings", {"thumbnail_interval": 5}),
    _Contract(_mocks.mock_settings_backups, "GET", "/api/settings/backups"),
    _Contract(
        _mocks.capture_settings_backups_restore,
        "POST",
        "/api/settings/backups/restore",
        {"file": "settings.json", "backup": _BACKUP},
    ),
    _Contract(
        _mocks.mock_validate_plex_config_folder, "POST", "/api/settings/validate-plex-config-folder", {"path": "/nope"}
    ),
    _Contract(_mocks.mock_validate_local_path, "POST", "/api/settings/validate-local-path", {"path": "/nope"}),
    _Contract(_mocks.mock_system_status, "GET", "/api/system/status"),
    _Contract(_mocks.mock_system_rescan_gpus, "POST", "/api/system/rescan-gpus", {}),
    _Contract(_mocks.mock_browse_directories, "GET", "/api/system/browse?path=/"),
    _Contract(_mocks.mock_token_set, "POST", "/api/token/set", _NEW_TOKEN),
    _Contract(lambda page: _mocks.mock_token_set(page, ok=False), "POST", "/api/token/set", _SHORT_TOKEN),
    _Contract(_mocks.mock_token_regenerate, "POST", "/api/token/regenerate", {}),
    _Contract(_mocks.mock_dashboard_defaults, "GET", "/api/system/config", partial=True),
    *(
        _Contract(_mocks.mock_dashboard_defaults, "GET", path)
        for path in (
            "/api/libraries",
            "/api/jobs?page=1",
            "/api/jobs/stats",
            "/api/jobs/workers",
            "/api/schedules",
            "/api/processing/state",
            "/api/webhooks/pending",
            "/api/system/version",
            "/api/system/notifications",
        )
    ),
    _Contract(_mocks.mock_version_with_update, "GET", "/api/system/version"),
    _Contract(_mocks.mock_media_servers_status, "GET", "/api/system/media-servers"),
    _Contract(_mocks.mock_worker_groups, "GET", "/api/worker-groups"),
    _Contract(_mocks.mock_worker_groups, "POST", "/api/worker-groups/cpu/scale", {"enabled": True}),
    _Contract(_mocks.mock_worker_groups, "POST", "/api/worker-groups/cpu/members/m1/scale", {"delta": 1}),
]


def _contract_id(contract: _Contract) -> str:
    refused = "-refused" if contract.body is _SHORT_TOKEN else ""
    return f"{contract.method} {contract.path}{refused}"


@pytest.fixture
def real_api(client: FlaskClient, auth_headers: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FlaskClient:
    """The real app with one Emby server, one worker group and one settings backup; media servers answer in-process."""
    signed_in = MediaBrowserAuthResult(ok=True, access_token="t", user_id="u", server_id="s", server_name="n")
    connected = ConnectionResult(ok=True, server_id="s", server_name="n", version="4.9", message="Connected")
    routes = "media_preview_generator.web.routes"
    monkeypatch.setattr(f"{routes}.api_server_auth.authenticate_emby_with_password", lambda **_: signed_in)
    monkeypatch.setattr(f"{routes}.api_server_auth.exchange_quick_connect", lambda **_: signed_in)
    monkeypatch.setattr(
        f"{routes}.api_server_auth.initiate_quick_connect",
        lambda **_: (QuickConnectInitiation(code="ABC123", secret="s"), "Initiated"),
    )
    monkeypatch.setattr(f"{routes}.api_server_auth.poll_quick_connect", lambda **_: (True, "Approved"))
    monkeypatch.setattr("media_preview_generator.web.plex_libraries._fetch_libraries_via_http", lambda *_, **__: [])
    monkeypatch.setattr("media_preview_generator.web.system_info.version_cache", {"result": None, "fetched_at": 0.0})
    monkeypatch.setattr("media_preview_generator.web.version_check.get_latest_github_release", lambda: "1.0.0")
    monkeypatch.setattr("media_preview_generator.web.version_check.get_branch_head_sha", lambda _branch: "0" * 40)
    monkeypatch.setattr(EmbyServer, "test_connection", lambda _self: connected)
    monkeypatch.setattr(
        EmbyServer, "list_libraries", lambda _self: [Library(id="1", name="Films", remote_paths=("/m",), enabled=True)]
    )
    settings = get_settings_manager()
    settings.update({"media_servers": [{**_EMBY, "id": "emby-1", "enabled": True}]})
    cpu_group = {
        "id": "cpu",
        "name": "CPU workers",
        "enabled": True,
        "availability": {"mode": "always", "windows": []},
        "members": [{"id": "m1", "resource": "cpu", "device": None, "count": 1, "job_types": ["previews"]}],
    }
    settings.update_worker_groups([cpu_group], expected_revision=settings.worker_groups_revision)
    (tmp_path / _BACKUP).write_text((tmp_path / "settings.json").read_text())
    client.environ_base["HTTP_X_AUTH_TOKEN"] = auth_headers["X-Auth-Token"]
    return client


@pytest.mark.parametrize("contract", CONTRACTS, ids=_contract_id)
def test_mock_answers_with_the_status_and_keys_of_the_real_route(contract: _Contract, real_api: FlaskClient) -> None:
    page = _Page()
    contract.install(page)

    mocked = page.request(contract.method, contract.path, contract.body)
    real = real_api.open(contract.path, method=contract.method, json=contract.body)

    assert mocked is not None, "no mock answered"
    status, answer = mocked
    assert status == real.status_code, real.get_data(as_text=True)
    keys = set(real.get_json())
    assert set(answer) - keys == set(), "the mock sends keys the API doesn't"
    if not contract.partial:
        assert keys - set(answer) == set(), "the mock leaves out keys the API sends"


def test_full_backup_restore_mock_answers_with_the_keys_of_the_real_route(
    flask_app: Flask, tmp_path: Path, auth_headers: dict
) -> None:
    page = _Page()
    _mocks.mock_full_backup_restore(page)
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as backup:
        backup.writestr("settings.json", json.dumps({"setup_complete": True}))
    flask_app.config["WTF_CSRF_ENABLED"] = False
    get_settings_manager().complete_setup()
    browser = flask_app.test_client()
    sign_in(browser)

    mocked = page.request("POST", "/api/settings/full-backup/restore")
    real = browser.post(
        "/api/settings/full-backup/restore",
        data={"backup": (io.BytesIO(archive.getvalue()), "backup.zip")},
        content_type="multipart/form-data",
    )

    assert mocked is not None
    assert (mocked[0], set(mocked[1])) == (real.status_code, set(real.get_json()))


def test_first_preview_mock_answers_with_the_keys_of_the_real_routes(
    real_api: FlaskClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The job never runs: its result and its preview are put where it would leave them.
    monkeypatch.setattr("media_preview_generator.web.routes.api_jobs.start_job_async", lambda *_, **__: None)
    page = _Page()
    _mocks.mock_first_preview(page)
    video = str(tmp_path / "Film.mkv")
    body = {"file_paths": [video], "server_id": "emby-1"}
    films = {"id": "1", "name": "Films", "remote_paths": [str(tmp_path)], "enabled": True}

    started = real_api.post("/api/jobs/manual", json=body)
    job_id = started.get_json()["id"]
    get_job_manager().record_file_result(job_id, video, "generated", "CPU fallback after GPU error")
    get_settings_manager().update({"media_servers": [{**_EMBY, "id": "emby-1", "enabled": True, "libraries": [films]}]})
    Path(video).write_bytes(b"video")
    write_bif(tmp_path / "Film-320-10.bif", frames=40)
    requests = [
        ("POST", "/api/jobs/manual", body, started),
        ("GET", "/api/jobs/job-1", None, real_api.get(f"/api/jobs/{job_id}")),
        ("GET", "/api/jobs/job-1/files", None, real_api.get(f"/api/jobs/{job_id}/files")),
        ("GET", f"/api/inspector/file?path={video}", None, real_api.get(f"/api/inspector/file?path={video}")),
    ]

    for method, path, sent, real in requests:
        mocked = page.request(method, path, sent)
        assert mocked is not None, path
        assert mocked[0] == real.status_code, real.get_data(as_text=True)
        assert _names(mocked[1]) - _names(real.get_json()) == set(), path


def _names(answer: Any, where: str = "") -> set[str]:
    """Every name in an answer, the nested ones as ``preview.kind``; a list counts as its first entry."""
    if isinstance(answer, list):
        return _names(answer[0], where) if answer else set()
    if not isinstance(answer, dict):
        return set()
    return {where + key for key in answer}.union(*(_names(value, f"{where}{key}.") for key, value in answer.items()))


def test_every_shared_mock_has_a_contract() -> None:
    # A lambda in the list wraps a mock that is also listed by name.
    covered = {contract.install.__name__ for contract in CONTRACTS} | {"mock_full_backup_restore", "mock_first_preview"}
    # Its caller gives the URL and the answer, so there is no one route to compare it with.
    covered.add("capture_posts")
    # It only installs mocks that each have their own contract.
    covered.add("mock_wizard")
    mocks = {
        name for name, _ in inspect.getmembers(_mocks, inspect.isfunction) if name.startswith(("mock_", "capture_"))
    }
    assert mocks - covered == set()


class TestCombinedMocks:
    """Mocks that share a URL each answer their own methods and leave the rest to the other, in either order."""

    @pytest.mark.parametrize(
        ("install", "method", "path"),
        [
            (_mocks.mock_servers_list, "POST", "/api/servers"),
            (_mocks.capture_servers_save, "DELETE", "/api/servers"),
            (_mocks.capture_servers_save, "DELETE", "/api/servers/srv-test-1"),
            (_mocks.mock_settings_get, "POST", "/api/settings"),
            (_mocks.capture_settings_save, "GET", "/api/settings"),
            (_mocks.mock_settings_backups, "POST", "/api/settings/backups"),
        ],
    )
    def test_a_method_a_mock_does_not_serve_reaches_the_older_one(
        self, install: Callable[[Any], Any], method: str, path: str
    ) -> None:
        page = _Page()
        page.route(f"**{path}", lambda route: route.fulfill(status=299, json={"answered_by": "the older mock"}))
        install(page)

        assert page.request(method, path) == (299, {"answered_by": "the older mock"})

    @pytest.mark.parametrize("save_first", [True, False])
    def test_settings_read_and_save_work_together_in_either_order(self, save_first: bool) -> None:
        page = _Page()
        saves: list[dict] = []
        if save_first:
            saves = _mocks.capture_settings_save(page)
        _mocks.mock_settings_get(page, {"thumbnail_interval": 7})
        if not save_first:
            saves = _mocks.capture_settings_save(page)

        assert page.request("GET", "/api/settings") == (200, {"thumbnail_interval": 7})
        assert page.request("POST", "/api/settings", {"thumbnail_interval": 8}) == (200, {"success": True})
        assert saves == [{"thumbnail_interval": 8}]


class TestQuickConnect:
    def test_authenticates_on_the_poll_it_was_told_to(self) -> None:
        page = _Page()
        polls = _mocks.mock_jellyfin_quick_connect(page, poll_attempts_until_authenticated=3)

        answers = [page.request("POST", f"{_QUICK_CONNECT_PATH}/poll", _QUICK_CONNECT) for _ in range(4)]

        assert [answer[1]["authenticated"] for answer in answers if answer] == [False, False, True, True]
        assert polls == [False, False, True, True]


class TestWorkerGroups:
    """The scaling rules of ``jobs.group_settings.scale_saved_member``, which keys alone don't show."""

    @staticmethod
    def _scale(page: _Page, target: str, delta: int) -> tuple[int, Any]:
        answer = page.request("POST", f"/api/worker-groups/{target}/scale", {"delta": delta})
        assert answer is not None
        return answer

    @pytest.mark.parametrize(
        ("target", "count", "delta"),
        [
            ("cpu/members/m1", MAX_CPU_WORKERS, 1),
            ("cpu/members/m1", 1, -1),
            ("gpu/members/m1", MAX_GPU_WORKERS, 1),
            ("gpu/members/m1", 1, -1),
        ],
    )
    def test_a_count_out_of_range_is_refused_and_changes_nothing(self, target: str, count: int, delta: int) -> None:
        page = _Page()
        state = _mocks.mock_worker_groups(page)["state"]
        member = next(g for g in state["groups"] if g["id"] == target[:3])["members"][0]
        member["count"] = count

        status, answer = self._scale(page, target, delta)

        assert (status, set(answer)) == (400, {"error"})
        assert (member["count"], state["revision"]) == (count, 1)

    @pytest.mark.parametrize("count", [0, MAX_CPU_WORKERS + 1])
    def test_a_saved_member_count_out_of_range_is_refused_as_the_app_refuses_it(self, count: int) -> None:
        page = _Page()
        state = _mocks.mock_worker_groups(page)["state"]
        groups = copy.deepcopy(state["groups"])
        groups[0]["members"][0]["count"] = count

        status, answer = page.request("PUT", "/api/worker-groups", {"groups": groups, "revision": 1})

        assert status == 400
        assert "worker count must be between 1 and 64" in answer["error"]
        assert state["revision"] == 1

    def test_a_count_in_range_is_stored(self) -> None:
        page = _Page()
        state = _mocks.mock_worker_groups(page, cpu_count=32)["state"]

        status, answer = self._scale(page, "cpu/members/m1", 1)

        assert (status, answer["groups"][0]["members"][0]["count"], answer["revision"]) == (200, 33, 2)
        assert state["groups"][0]["members"][0]["count"] == 33

    def test_a_disabled_group_and_an_unknown_target_are_refused(self) -> None:
        page = _Page()
        _mocks.mock_worker_groups(page, cpu_count=0)

        assert self._scale(page, "cpu/members/m1", 1)[0] == 409
        assert self._scale(page, "gpu/members/gone", 1)[0] == 404
        assert self._scale(page, "gone/members/m1", 1)[0] == 404


class TestInspectorImages:
    """The Inspector's mocked thumbnails: an image comes from the preview it was asked of, or not at all."""

    @staticmethod
    def _ask(route: str, **query: str) -> tuple[int, fx.InspectorApi]:
        page = _Page()
        api = fx.InspectorApi()
        for file, item in (fx.checked_episode(), fx.checked_film()):
            api.add(file, item)
        fx.install(page, api)
        answer = page.request("GET", f"{route}?{urlencode({**query, 'index': 3})}")
        assert answer is not None
        return answer[0], api

    @pytest.mark.parametrize("bif", [fx.PLEX_BIF, fx.FILM_BIF, fx.EMBY_FILM_BIF])
    def test_a_bif_frame_is_found_by_its_path(self, bif: str) -> None:
        status, api = self._ask("/api/bif/frame", path=bif)

        assert (status, api.image_requests) == (200, [(bif, 3)])

    def test_a_trickplay_frame_is_found_by_its_server_and_folder(self) -> None:
        folder = fx.checked_episode()[0]["previews"][1]["sheets_dir"]

        status, api = self._ask("/api/bif/trickplay/frame", server_id="jf-1", sheets_dir=folder)

        assert (status, api.image_requests) == (200, [(folder, 3)])

    def test_an_unknown_preview_has_no_image(self) -> None:
        folder = fx.checked_episode()[0]["previews"][1]["sheets_dir"]

        assert self._ask("/api/bif/frame", path="/plex/other.bif")[0] == 404
        assert self._ask("/api/bif/trickplay/frame", server_id="plex-1", sheets_dir=folder)[0] == 404
        assert self._ask("/api/bif/trickplay/frame", server_id="jf-1", sheets_dir="/other")[0] == 404
