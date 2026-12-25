"""E2E: the redesigned Servers page and Add/Edit server modal.

Every API the page touches is mocked with ``page.route``: the server list and single-server GET, the PUT Save sends
(captured and compared whole), the Add flow's test-connection and create POSTs, the readiness probe, the marker status,
the Plex webhook and the Jellyfin Quick Connect endpoints. Payload assertions compare the full body the page sends, not
just that a request happened. The per-vendor parity check reads ``tests/data/server_modal_ids.txt`` (the committed
146-row inventory of the modal).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from playwright.sync_api import Page, Route, expect

from ._helpers import (
    PHONE,
    _libraries,
    expect_modal_shown,
    open_add_server,
    settle,
    touch_edit_form,
    wait_until,
    watch_modal_shown,
)
from ._mocks import _fulfill_json

pytestmark = pytest.mark.e2e

DATA_FILE = Path(__file__).resolve().parents[1] / "data" / "server_modal_ids.txt"
VENDORS = ("plex", "emby", "jellyfin")
LETTER = {"plex": "P", "emby": "E", "jellyfin": "J"}
CONFIRMED_AT = "2026-09-01T10:00:00+00:00"
EDIT_TABS = ("general", "health", "processing", "libraries", "paths", "excludes", "automation")
URLS = {"plex": "http://plex.invalid:32400", "emby": "http://emby.invalid:8096", "jellyfin": "http://jf.invalid:8096"}


# ---------------------------------------------------------------------------
# Fixtures: servers and mocked API
# ---------------------------------------------------------------------------


def _server(vendor: str, server_id: str | None = None, **overrides) -> dict:
    server = {
        "id": server_id or f"{vendor}-1",
        "type": vendor,
        "name": f"{vendor.title()} Lab",
        "enabled": True,
        "url": URLS[vendor],
        "verify_ssl": True,
        "timeout": 30,
        "auth": {"method": "token" if vendor == "plex" else "api_key"},
        "libraries": _libraries(vendor),
        "path_mappings": [
            {
                "remote_prefix": "/data/movies",
                "plex_prefix": "/data/movies",
                "local_prefix": "/mnt/movies",
                "webhook_prefixes": ["/media"],
            }
        ],
        "exclude_paths": [{"value": "/data/Trailers/", "type": "path"}],
        "output": {
            "plex": {"adapter": "plex_bundle", "plex_config_folder": "/tmp", "frame_interval": 10},
            "emby": {},
            "jellyfin": {"save_with_media": True, "width": 320},
        }[vendor],
        "markers": {
            "plex": {
                "enabled": False,
                "library_ids": None,
                "plex": {"db_write_confirmed_at": CONFIRMED_AT, "on_plex_redetect": "restore"},
            },
            "emby": {"enabled": False, "library_ids": None},
            "jellyfin": {"enabled": False, "library_ids": None},
        }[vendor],
    }
    if vendor == "plex":
        server["loudness"] = {"enabled": False, "library_ids": None}
    server.update(overrides)
    return server


def _check(cid: str, label: str, severity: str, current: object, recommended: object, reason: str) -> dict:
    action = {"action": "apply_flag", "args": {"value": recommended}, "confirm": None}
    return {
        "id": cid,
        "label": label,
        "tooltip": f"About {label}",
        "explanation": f"<p>{label}: details.</p>",
        "ok": False,
        "severity": severity,
        "current": current,
        "recommended": recommended,
        "actions": {"enable": action, "disable": action},
        "fix_action": "enable" if recommended else "disable",
        "reason": reason,
        "meta": {},
    }


def _readiness(vendor: str) -> dict:
    if vendor == "plex":
        checks = [
            _check(
                "scan-auto",
                "Scan my library automatically",
                "recommended",
                False,
                True,
                "Plex reacts to filesystem changes.",
            ),
            _check(
                "scan-partial",
                "Run a partial scan when changes are detected",
                "recommended",
                False,
                True,
                "Re-scans only what changed.",
            ),
        ]
        section = {
            "id": "library_settings",
            "title": "Library settings",
            "ok": False,
            "severity": "recommended",
            "checks": checks,
        }
    elif vendor == "jellyfin":
        checks = [
            _check(
                "trickplay",
                "Trickplay enabled in Jellyfin",
                "critical",
                False,
                True,
                "Jellyfin ignores our previews when this is off.",
            ),
            _check(
                "next-to-media",
                "Look for trickplay next to the media file",
                "critical",
                False,
                True,
                "Reads previews from the media folder.",
            ),
        ]
        section = {
            "id": "library_settings",
            "title": "Library settings",
            "ok": False,
            "severity": "critical",
            "checks": checks,
        }
    else:
        checks = [
            {
                **_check("reachable", "Server is reachable", "critical", "reachable", "reachable", ""),
                "ok": True,
                "actions": {},
            }
        ]
        section = {"id": "status", "title": "Status", "ok": True, "severity": "info", "checks": checks}
    return {"vendor": vendor, "overall_ok": vendor == "emby", "sections": [section]}


def _row(cid: str, severity: str = "recommended", **overrides) -> dict:
    """One failing Setup health check with a fix, labelled by its id."""
    row = _check(cid, cid, severity, False, True, "why")
    row.update(overrides)
    return row


def _readiness_of(*checks: dict, section: str = "library_settings") -> dict:
    return {
        "vendor": "emby",
        "sections": [
            {"id": section, "title": "Checks", "ok": False, "severity": "recommended", "checks": list(checks)}
        ],
    }


def _answer_readiness(page: Page, body: dict) -> None:
    page.route("**/api/servers/*/previews-readiness", lambda route: _fulfill_json(route, body))


def _marker_status(server: dict) -> dict:
    vendor = server["type"]
    details = (
        {
            "db_path": "/plex/Library/Plug-in Support/Databases/com.plexapp.plugins.library.db",
            "fs_type": "ext4",
            "lock_holder": True,
            "plex_pass": True,
            "detection": {"intro": "never", "credits": "never"},
        }
        if vendor == "plex"
        else {"plugin_version": "1.0.0.0"}
    )
    return {
        "server_id": server["id"],
        "server_type": vendor,
        "enabled": server["markers"]["enabled"],
        "settings": server["markers"],
        "capability": {"state": "ready", "message": "", "details": details, "warning": ""},
        "can_show": ["intro", "credits"],
        "libraries": [
            {"id": lib["id"], "name": lib["name"], "kind": lib["kind"], "default_selected": True}
            for lib in server["libraries"]
        ],
    }


def _mock_api(page: Page, servers: list[dict], *, unreachable: tuple[str, ...] = ()) -> dict:
    """Route every endpoint the Servers page and its modals call; returns the captured request bodies."""
    captured: dict = {"puts": [], "posts": [], "tests": [], "patches": []}
    by_id = {server["id"]: server for server in servers}

    def list_handler(route: Route) -> None:
        if route.request.method == "POST":
            captured["posts"].append(route.request.post_data_json)
            _fulfill_json(route, {"id": "new-1", **route.request.post_data_json})
        else:
            _fulfill_json(route, {"servers": servers})

    def single_handler(route: Route) -> None:
        server_id = route.request.url.split("?")[0].rstrip("/").rsplit("/", 1)[-1]
        server = by_id.get(server_id, {})
        if route.request.method == "PUT":
            captured["puts"].append(route.request.post_data_json)
        _fulfill_json(route, server)

    def probe_handler(route: Route) -> None:
        server_id = route.request.url.split("/servers/")[1].split("/")[0]
        if server_id in unreachable:
            _fulfill_json(route, {"ok": False, "message": "Connection refused"})
        else:
            version = {"plex": "Plex 1.43.4", "emby": "Emby 4.9.1", "jellyfin": "Jellyfin 10.11.1"}
            _fulfill_json(route, {"ok": True, "message": "Connected", "version": version[by_id[server_id]["type"]]})

    def enabled_handler(route: Route) -> None:
        captured["patches"].append(route.request.post_data_json)
        _fulfill_json(route, {"enabled": route.request.post_data_json["enabled"]})

    def probe_new_handler(route: Route) -> None:
        captured["tests"].append(route.request.post_data_json)
        _fulfill_json(route, {"ok": True, "server_name": "Home Server", "version": "1.2.3"})

    for server_id in by_id:
        page.route(f"**/api/servers/{server_id}", single_handler)
    page.route("**/api/servers", list_handler)
    page.route("**/api/servers/*/test-connection", probe_handler)
    page.route("**/api/servers/*/enabled", enabled_handler)
    page.route("**/api/servers/test-connection", probe_new_handler)
    page.route(
        "**/api/servers/*/previews-readiness",
        lambda route: _fulfill_json(
            route, _readiness(by_id[route.request.url.split("/servers/")[1].split("/")[0]]["type"])
        ),
    )
    page.route("**/api/servers/*/refresh-libraries", lambda route: _fulfill_json(route, {"ok": True}))
    page.route(
        "**/api/markers/servers/*/status*",
        lambda route: _fulfill_json(
            route, _marker_status(by_id[route.request.url.split("/servers/")[1].split("/")[0]])
        ),
    )
    page.route(
        "**/api/settings/plex_webhook/status*",
        lambda route: _fulfill_json(
            route,
            {
                "registered_in_plex": False,
                "has_plex_pass": True,
                "default_url": "http://localhost/api/webhooks/server/x",
            },
        ),
    )
    page.route(
        "**/api/settings/*_webhook/info*",
        lambda route: _fulfill_json(
            route,
            {
                "webhook_url": "http://localhost/api/webhooks/server/x",
                "auth_header_name": "X-Auth-Token",
                "plugin": {
                    "plugin_name": "Webhook plugin",
                    "install_url": "https://example.com",
                    "config_steps": ["Step one", "Step two"],
                },
            },
        ),
    )
    page.route("**/api/schedules", lambda route: _fulfill_json(route, {"schedules": []}))
    page.route(
        "**/api/settings/validate-*", lambda route: _fulfill_json(route, {"exists": True, "detail": "valid folder"})
    )
    return captured


def _open_edit(page: Page, app_url: str, server_id: str) -> None:
    page.goto(f"{app_url}/servers")
    button = page.locator(f".edit-server-btn[data-id='{server_id}']")
    button.wait_for(state="visible", timeout=10000)
    watch_modal_shown(page, "editServerModal")
    button.click()
    expect(page.locator("#editServerModal")).to_be_visible(timeout=5000)
    expect_modal_shown(page, "editServerModal")


def _switch_to(page: Page, server_id: str) -> None:
    """Close the open Edit dialog and open another server's, without loading the page again."""
    page.locator("#editServerModal .btn-close").first.click()
    expect(page.locator("#editServerModal")).to_be_hidden()
    watch_modal_shown(page, "editServerModal")
    page.locator(f".edit-server-btn[data-id='{server_id}']").click()
    expect_modal_shown(page, "editServerModal")


def _hold(page: Page, pattern: str) -> list[Route]:
    """Route ``pattern`` to a list the test answers when it chooses to."""
    held: list[Route] = []
    page.route(pattern, lambda route: held.append(route))
    return held


def _tab(page: Page, tab: str) -> None:
    page.locator(f'#editServerModal [data-bs-target="#edit-tab-{tab}"]').click()
    expect(page.locator(f"#edit-tab-{tab}")).to_be_visible(timeout=5000)


def _save(page: Page, server_id: str) -> dict:
    with page.expect_response(
        lambda r: r.url.endswith(f"/api/servers/{server_id}") and r.request.method == "PUT"
    ) as answered:
        page.locator("#editServerSave").click()
    expect(page.locator("#editServerModal")).to_be_hidden(timeout=10000)
    return answered.value.request.post_data_json


def _entries() -> list[tuple[int, str, str, str, str]]:
    entries = []
    for line in DATA_FILE.read_text(encoding="utf-8").splitlines():
        if line.strip() and not line.startswith("#"):
            row, vendors, tab, mode, selector = line.split("\t")
            entries.append((int(row), vendors, tab, mode, selector))
    return entries


def _check_entries(page: Page, vendor: str, entries: list[tuple[int, str, str, str, str]]) -> None:
    for row, vendors, _tab_name, mode, selector in entries:
        located = page.locator(selector).first
        if mode == "attached":
            expect(located, f"row {row}: {selector}").to_be_attached(timeout=5000)
        elif LETTER[vendor] in vendors:
            expect(located, f"row {row}: {selector} should show for {vendor}").to_be_visible(timeout=5000)
        else:
            expect(located, f"row {row}: {selector} should be hidden for {vendor}").not_to_be_visible(timeout=5000)


# ---------------------------------------------------------------------------
# Parity: every inventoried control is where the inventory says, per vendor
# ---------------------------------------------------------------------------


class TestInventoryParity:
    @pytest.mark.parametrize("vendor", VENDORS)
    def test_edit_modal_shows_each_inventoried_control_for_its_vendors_when_every_tab_is_opened(
        self, authed_page: Page, app_url: str, vendor: str
    ) -> None:
        server = _server(vendor)
        _mock_api(authed_page, [server])
        _open_edit(authed_page, app_url, server["id"])
        entries = _entries()
        _check_entries(authed_page, vendor, [e for e in entries if e[2] == "frame"])
        for tab in EDIT_TABS:
            _tab(authed_page, tab)
            _check_entries(authed_page, vendor, [e for e in entries if e[2] == tab])

    @pytest.mark.parametrize("vendor", VENDORS)
    def test_add_flow_shows_each_inventoried_control_for_its_vendors_when_every_step_is_reached(
        self, authed_page: Page, app_url: str, vendor: str
    ) -> None:
        _mock_api(authed_page, [_server("plex")])
        open_add_server(authed_page, app_url)
        entries = _entries()
        _check_entries(authed_page, vendor, [e for e in entries if e[2] == "add-type"])

        authed_page.locator(f'.server-type-btn[data-type="{vendor}"]').click()
        expect(authed_page.locator("#step-connect")).to_be_visible(timeout=3000)
        _check_entries(authed_page, vendor, [e for e in entries if e[2] == "add-connect"])

        authed_page.locator("#serverUrl").fill(URLS[vendor])
        authed_page.locator("#serverName").fill("Home Server")
        if vendor == "plex":
            authed_page.evaluate("document.querySelector('#plexToken').value = 'tok'")
        else:
            authed_page.locator('label[for="auth-key"]').click()
            authed_page.locator("#authApiKey").fill("key")
        authed_page.locator("#step-connect-test").click()
        expect(authed_page.locator("#step-result")).to_be_visible(timeout=3000)
        _check_entries(authed_page, vendor, [e for e in entries if e[2] == "add-result"])


# ---------------------------------------------------------------------------
# Edit: exact PUT payloads per vendor
# ---------------------------------------------------------------------------


def _expected_libraries(vendor: str, disabled: tuple[str, ...] = ()) -> list[dict]:
    libraries = _libraries(vendor)
    for library in libraries:
        library["enabled"] = library["id"] not in disabled
    return libraries


def test_apply_to_all_servers_asks_before_it_clears_the_other_servers_list(authed_page: Page, app_url: str) -> None:
    _mock_api(authed_page, [_server("emby"), _server("jellyfin")])
    puts: list[dict] = []
    authed_page.on("request", lambda r: puts.append(r.post_data_json) if r.method == "PUT" else None)
    _open_edit(authed_page, app_url, "emby-1")
    _tab(authed_page, "paths")
    expect(authed_page.locator("#editApplyPathMappingsAll")).to_have_attribute(
        "title", "Replace these mappings on every other server"
    )
    authed_page.locator(".pm-remove").first.click()

    watch_modal_shown(authed_page, "appConfirmModal")
    authed_page.locator("#editApplyPathMappingsAll").click()
    expect_modal_shown(authed_page, "appConfirmModal")
    expect(authed_page.locator("#appConfirmModalBody")).to_contain_text("1 other server")
    expect(authed_page.locator("#appConfirmModalBody")).to_contain_text("removed")
    authed_page.locator("#appConfirmModalCancelBtn").click()
    expect(authed_page.locator("#appConfirmModal")).to_be_hidden()
    assert puts == []

    watch_modal_shown(authed_page, "appConfirmModal")
    authed_page.locator("#editApplyPathMappingsAll").click()
    expect_modal_shown(authed_page, "appConfirmModal")
    authed_page.locator("#appConfirmModalOkBtn").click()
    expect(authed_page.locator("#editServerResult")).to_contain_text("1 other server")
    assert puts == [{"path_mappings": []}]


class TestEditPayloads:
    def test_plex_edit_sends_the_complete_put_when_every_section_is_changed(
        self, authed_page: Page, app_url: str
    ) -> None:
        server = _server("plex")
        captured = _mock_api(authed_page, [server])
        _open_edit(authed_page, app_url, server["id"])

        authed_page.locator("#editServerDisplayName").fill("Plex Renamed")
        authed_page.locator("#editServerUrl").fill("http://plex.renamed:32400")
        authed_page.locator("label[for='editServerVerifySsl']").click()
        authed_page.locator("#editServerEnabled").uncheck()
        authed_page.locator("#editPlexConfigFolder").fill("/plex-config")
        authed_page.locator("#editCredToggle").click()
        authed_page.locator("#editReauthPlexToken").fill("rotated-token")
        _tab(authed_page, "processing")
        authed_page.locator("#editPlexChapterThumbnails").check()
        authed_page.locator("#loudnessEnabled").check()
        authed_page.locator("#markersEnabled").check()
        authed_page.locator("label[for='markersRedetectKeep']").click()
        _tab(authed_page, "libraries")
        authed_page.locator("#editLibraryList .edit-lib-toggle[data-id='3']").uncheck()
        _tab(authed_page, "paths")
        authed_page.locator(".pm-local").first.fill("/mnt/new-movies")
        _tab(authed_page, "excludes")
        authed_page.locator("#editAddExcludePath").click()
        authed_page.locator(".ep-value").nth(1).fill("^/data/Samples/")
        authed_page.locator(".ep-type").nth(1).select_option("regex")

        assert _save(authed_page, server["id"]) == {
            "name": "Plex Renamed",
            "url": "http://plex.renamed:32400",
            "verify_ssl": False,
            "enabled": False,
            "auth": {"method": "token", "token": "rotated-token"},
            "path_mappings": [
                {
                    "remote_prefix": "/data/movies",
                    "plex_prefix": "/data/movies",
                    "local_prefix": "/mnt/new-movies",
                    "webhook_prefixes": ["/media"],
                }
            ],
            "exclude_paths": [
                {"value": "/data/Trailers/", "type": "path"},
                {"value": "^/data/Samples/", "type": "regex"},
            ],
            "libraries": _expected_libraries("plex", disabled=("3",)),
            "output": {
                "adapter": "plex_bundle",
                "plex_config_folder": "/plex-config",
                "chapter_thumbnails": True,
            },
            "markers": {
                "enabled": True,
                "library_ids": None,
                "plex": {"db_write_confirmed_at": CONFIRMED_AT, "on_plex_redetect": "keep_plex"},
            },
            "loudness": {"enabled": True, "library_ids": None},
            "voice": {"enabled": False, "library_ids": None},
        }
        assert captured["puts"] != []

    def test_emby_edit_sends_the_complete_put_when_credentials_and_markers_are_changed(
        self, authed_page: Page, app_url: str
    ) -> None:
        server = _server("emby")
        _mock_api(authed_page, [server])
        _open_edit(authed_page, app_url, server["id"])

        authed_page.locator("#editServerDisplayName").fill("Emby Renamed")
        authed_page.locator("#editCredToggle").click()
        authed_page.locator("label[for='editReauthEmbyKey']").click()
        authed_page.locator("#editReauthEmbyApiKey").fill("emby-new-key")
        _tab(authed_page, "processing")
        authed_page.locator("#markersEnabled").check()
        authed_page.locator("label[for='markersEmbyRedetectKeep']").click()

        assert _save(authed_page, server["id"]) == {
            "name": "Emby Renamed",
            "url": URLS["emby"],
            "verify_ssl": True,
            "enabled": True,
            "auth": {"method": "api_key", "api_key": "emby-new-key"},
            "path_mappings": server["path_mappings"],
            "exclude_paths": server["exclude_paths"],
            "libraries": _expected_libraries("emby"),
            "markers": {"enabled": True, "library_ids": None, "emby": {"on_emby_redetect": "keep_emby"}},
            "loudness": {},
            "voice": {},
        }

    def test_jellyfin_edit_sends_the_complete_put_when_trickplay_moves_off_media_and_password_is_verified(
        self, authed_page: Page, app_url: str
    ) -> None:
        server = _server("jellyfin")
        _mock_api(authed_page, [server])
        authed_page.route(
            "**/api/servers/auth/jellyfin/password",
            lambda route: _fulfill_json(route, {"ok": True, "access_token": "jf-token", "user_id": "jf-user"}),
        )
        _open_edit(authed_page, app_url, server["id"])

        authed_page.locator("#editJellyfinSaveOffMedia").check()
        expect(authed_page.locator("#editJellyfinConfigFolderGroup")).to_be_visible()
        authed_page.locator("#editJellyfinConfigFolder").fill("/jf-config")
        authed_page.locator("#editCredToggle").click()
        authed_page.locator("label[for='editReauthJfPw']").click()
        authed_page.locator("#editReauthJfUsername").fill("admin")
        authed_page.locator("#editReauthJfPassword").fill("hunter2")
        authed_page.locator("#editReauthJfPwSubmit").click()
        expect(authed_page.locator("#editReauthJfPwStatus")).to_contain_text("Verified", timeout=5000)

        assert _save(authed_page, server["id"]) == {
            "name": server["name"],
            "url": URLS["jellyfin"],
            "verify_ssl": True,
            "enabled": True,
            "auth": {"method": "password", "access_token": "jf-token", "user_id": "jf-user"},
            "path_mappings": server["path_mappings"],
            "exclude_paths": server["exclude_paths"],
            "libraries": _expected_libraries("jellyfin"),
            "output": {"save_with_media": False, "jellyfin_config_folder": "/jf-config"},
            "markers": {"enabled": False, "library_ids": None},
            "loudness": {},
            "voice": {},
        }

    def test_plex_edit_leaves_the_stored_webhook_url_out_of_the_put_when_the_name_changes(
        self, authed_page: Page, app_url: str
    ) -> None:
        # The app merges ``output`` over the stored block, so a key the dialog sends back would undo a webhook
        # registered (or registered again) while the dialog was open.
        output = {"adapter": "plex_bundle", "plex_config_folder": "/tmp", "webhook_public_url": "http://old/hook"}
        server = _server("plex", output=output)
        _mock_api(authed_page, [server])
        _open_edit(authed_page, app_url, server["id"])

        authed_page.locator("#editServerDisplayName").fill("Plex Renamed")

        assert _save(authed_page, server["id"])["output"] == {
            "adapter": "plex_bundle",
            "plex_config_folder": "/tmp",
            "chapter_thumbnails": False,
        }

    def test_the_webhook_status_is_asked_for_the_server_that_is_open(self, authed_page: Page, app_url: str) -> None:
        servers = [_server("plex", "plex-1"), _server("plex", "plex-2", name="Second Plex")]
        _mock_api(authed_page, servers)
        asked: list[str] = []
        authed_page.on("request", lambda r: asked.append(r.url) if "plex_webhook/status" in r.url else None)

        _open_edit(authed_page, app_url, "plex-1")
        authed_page.locator("#editServerModal .btn-close").first.click()
        expect(authed_page.locator("#editServerModal")).to_be_hidden(timeout=5000)
        with authed_page.expect_request(lambda r: "plex_webhook/status" in r.url):
            authed_page.locator(".edit-server-btn[data-id='plex-2']").click()
        expect(authed_page.locator("#plexWebhookStatusBadge")).not_to_have_text("Checking…", timeout=5000)

        assert [url.split("server_id=")[1].split("&")[0] for url in asked] == ["plex-1", "plex-2"]

    def test_delete_in_the_edit_modal_removes_the_server_when_confirmed(self, authed_page: Page, app_url: str) -> None:
        server = _server("emby")
        _mock_api(authed_page, [server])
        deleted: list[str] = []
        authed_page.route(
            f"**/api/servers/{server['id']}",
            lambda route: (
                (deleted.append(route.request.url), _fulfill_json(route, {"ok": True}))
                if route.request.method == "DELETE"
                else route.fallback()
            ),
        )
        _open_edit(authed_page, app_url, server["id"])
        authed_page.locator("#editDeleteServerBtn").click()
        expect(authed_page.locator("#appConfirmModal")).to_be_visible(timeout=5000)
        authed_page.locator("#appConfirmModalOkBtn").click()
        expect(authed_page.locator("#editServerModal")).to_be_hidden(timeout=10000)
        assert len(deleted) == 1

    def test_test_connection_shows_a_status_pill_in_the_header_when_it_succeeds(
        self, authed_page: Page, app_url: str
    ) -> None:
        server = _server("plex")
        _mock_api(authed_page, [server])
        _open_edit(authed_page, app_url, server["id"])
        authed_page.locator("#editTestConnectionBtn").click()
        expect(authed_page.locator("#editTestConnectionResult")).to_contain_text("Connected", timeout=5000)
        expect(authed_page.locator("#editTestConnectionResult")).to_contain_text("Plex 1.43.4")
        expect(authed_page.locator("#editServerStatusPill")).to_contain_text("Connected")


# ---------------------------------------------------------------------------
# Tabs, Setup Health fix bar, unsaved-changes guard, mobile sheet
# ---------------------------------------------------------------------------


class TestEditTestConnectionSendsWhatIsOnScreen:
    def test_the_typed_url_switch_and_credential_are_posted(self, authed_page: Page, app_url: str) -> None:
        server = _server("emby")
        _mock_api(authed_page, [server])
        _open_edit(authed_page, app_url, server["id"])
        test_url = f"**/api/servers/{server['id']}/test-connection"
        authed_page.locator("#editServerUrl").fill("http://new.lan:8096")
        with authed_page.expect_request(test_url) as sent:
            authed_page.locator("#editTestConnectionBtn").click()
        assert sent.value.post_data_json == {"url": "http://new.lan:8096", "verify_ssl": True}

        authed_page.locator("#editCredToggle").click()
        authed_page.locator("label[for='editReauthEmbyKey']").click()
        authed_page.locator("#editReauthEmbyApiKey").fill("k")
        with authed_page.expect_request(test_url) as sent:
            authed_page.locator("#editTestConnectionBtn").click()
        assert sent.value.post_data_json["auth"] == {"method": "api_key", "api_key": "k"}


class TestEditSignInFollowsVerifySsl:
    """Signing in again from Edit server uses the Verify SSL certificate switch in the same window (#471)."""

    def test_password_sign_in_sends_verify_ssl_off_when_the_switch_is_off(
        self, authed_page: Page, app_url: str
    ) -> None:
        server = _server("jellyfin")
        _mock_api(authed_page, [server])
        sign_ins: list[dict] = []

        def sign_in(route: Route) -> None:
            sign_ins.append(route.request.post_data_json)
            _fulfill_json(route, {"ok": True, "access_token": "jf-token", "user_id": "jf-user"})

        authed_page.route("**/api/servers/auth/jellyfin/password", sign_in)
        _open_edit(authed_page, app_url, server["id"])
        authed_page.locator("#editServerVerifySsl").uncheck()
        authed_page.locator("#editCredToggle").click()
        authed_page.locator("label[for='editReauthJfPw']").click()
        authed_page.locator("#editReauthJfUsername").fill("admin")
        authed_page.locator("#editReauthJfPassword").fill("hunter2")
        authed_page.locator("#editReauthJfPwSubmit").click()
        expect(authed_page.locator("#editReauthJfPwStatus")).to_contain_text("Verified", timeout=5000)

        assert sign_ins == [{"url": URLS["jellyfin"], "username": "admin", "password": "hunter2", "verify_ssl": False}]


class TestEditModalBehaviour:
    def test_modal_keeps_one_height_when_tabs_change(self, authed_page: Page, app_url: str) -> None:
        server = _server("plex")
        _mock_api(authed_page, [server])
        _open_edit(authed_page, app_url, server["id"])
        heights = set()
        for tab in EDIT_TABS:
            _tab(authed_page, tab)
            box = authed_page.locator("#editServerModal .modal-content").bounding_box()
            assert box is not None
            heights.add(round(box["height"]))
        assert len(heights) == 1, f"the dialog changed height between tabs: {sorted(heights)}"

    def test_setup_health_fix_bar_stays_in_view_and_badge_counts_issues_when_probe_finds_problems(
        self, authed_page: Page, app_url: str
    ) -> None:
        server = _server("jellyfin")
        _mock_api(authed_page, [server])
        _open_edit(authed_page, app_url, server["id"])
        marker = authed_page.locator("#editHealthTabMarker")
        expect(marker).to_have_text("2", timeout=5000)
        expect(marker).to_have_class(re.compile(r"\bbad\b"))

        _tab(authed_page, "health")
        bar = authed_page.locator("#editReadinessFixControls")
        expect(bar).to_be_visible(timeout=5000)
        expect(authed_page.locator("#editReadinessFixCriticalBtn")).to_be_visible()
        expect(authed_page.locator("#editReadinessFixAllBtn")).to_be_visible()
        panes = authed_page.locator("#editServerModal .sm-panes").bounding_box()
        bar_box = bar.bounding_box()
        assert panes is not None and bar_box is not None
        assert bar_box["y"] + bar_box["height"] <= panes["y"] + panes["height"] + 1, "the fix bar is cut off"
        assert bar_box["y"] + bar_box["height"] >= panes["y"] + panes["height"] - 30, (
            "the fix bar is not pinned to the bottom"
        )

        authed_page.locator("#editReadinessFixAllBtn").click()
        expect(authed_page.locator("#readinessFixPlanList")).to_contain_text(
            "Trickplay enabled in Jellyfin", timeout=5000
        )

    def test_save_is_disabled_until_a_change_and_close_asks_before_discarding_edits(
        self, authed_page: Page, app_url: str
    ) -> None:
        server = _server("emby")
        _mock_api(authed_page, [server])
        _open_edit(authed_page, app_url, server["id"])
        save = authed_page.locator("#editServerSave")
        expect(save).to_be_disabled()
        expect(authed_page.locator("#editServerDirty")).to_be_hidden()

        authed_page.locator("#editServerDisplayName").fill("Changed name")
        expect(save).to_be_enabled()
        expect(authed_page.locator("#editServerDirty")).to_be_visible()

        authed_page.locator("#editServerCancel").click()
        expect(authed_page.locator("#editServerDiscardBar")).to_be_visible()
        expect(authed_page.locator("#editServerModal")).to_be_visible()
        authed_page.locator("#editServerKeepEditing").click()
        expect(authed_page.locator("#editServerDiscardBar")).to_be_hidden()
        expect(authed_page.locator("#editServerDisplayName")).to_have_value("Changed name")

        authed_page.locator("#editServerCancel").click()
        authed_page.locator("#editServerDiscardConfirm").click()
        expect(authed_page.locator("#editServerModal")).to_be_hidden(timeout=5000)

        authed_page.locator(f".edit-server-btn[data-id='{server['id']}']").click()
        expect(authed_page.locator("#editServerModal")).to_be_visible(timeout=5000)
        expect(authed_page.locator("#editServerDisplayName")).to_have_value(server["name"])
        expect(save).to_be_disabled()

    def test_clean_modal_closes_without_asking_when_nothing_was_changed(self, authed_page: Page, app_url: str) -> None:
        server = _server("emby")
        _mock_api(authed_page, [server])
        _open_edit(authed_page, app_url, server["id"])
        authed_page.locator("#editServerCancel").click()
        expect(authed_page.locator("#editServerModal")).to_be_hidden(timeout=5000)

    def test_ctrl_enter_saves_when_the_form_has_changes(self, authed_page: Page, app_url: str) -> None:
        server = _server("jellyfin")
        _mock_api(authed_page, [server])
        _open_edit(authed_page, app_url, server["id"])
        authed_page.locator("#editServerDisplayName").fill("Saved with keys")
        with authed_page.expect_response(
            lambda r: r.url.endswith(f"/api/servers/{server['id']}") and r.request.method == "PUT"
        ) as answered:
            authed_page.locator("#editServerDisplayName").press("Control+Enter")
        assert answered.value.request.post_data_json["name"] == "Saved with keys"
        expect(authed_page.locator("#editServerModal")).to_be_hidden(timeout=10000)

    def test_save_error_shows_in_the_footer_when_the_server_rejects_the_save(
        self, authed_page: Page, app_url: str
    ) -> None:
        server = _server("emby")
        _mock_api(authed_page, [server])
        authed_page.route(
            f"**/api/servers/{server['id']}",
            lambda route: (
                _fulfill_json(route, {"error": "URL is not reachable"}, 400)
                if route.request.method == "PUT"
                else _fulfill_json(route, server)
            ),
        )
        _open_edit(authed_page, app_url, server["id"])
        touch_edit_form(authed_page)
        authed_page.locator("#editServerSave").click()
        result = authed_page.locator("#editServerModal .modal-footer #editServerResult")
        expect(result).to_contain_text("URL is not reachable", timeout=5000)
        expect(authed_page.locator("#editServerModal")).to_be_visible()
        expect(authed_page.locator("#editServerSave")).to_be_enabled()

    def test_late_webhook_status_of_another_server_is_dropped(self, authed_page: Page, app_url: str) -> None:
        first, second = _server("plex", "plex-a"), _server("plex", "plex-b")
        _mock_api(authed_page, [first, second])
        held: list[Route] = []

        def status(route: Route) -> None:
            if route.request.url.endswith("plex-a"):
                held.append(route)
                return
            _fulfill_json(route, {"registered_in_plex": False, "public_url": "http://second.invalid/hook"})

        authed_page.route("**/api/settings/plex_webhook/status*", status)
        _open_edit(authed_page, app_url, first["id"])
        wait_until(authed_page, lambda: held)
        _switch_to(authed_page, second["id"])
        url = authed_page.locator("#plexWebhookPublicUrl")
        expect(url).to_have_value("http://second.invalid/hook")

        _fulfill_json(held[0], {"registered_in_plex": True, "public_url": "http://first.invalid/hook"})
        settle(authed_page)

        expect(url).to_have_value("http://second.invalid/hook")
        expect(authed_page.locator("#plexWebhookStatusBadge")).to_have_text("Not registered")

    def test_late_answers_of_another_server_stay_out_of_the_dialog(self, authed_page: Page, app_url: str) -> None:
        emby, jellyfin = _server("emby"), _server("jellyfin")
        _mock_api(authed_page, [emby, jellyfin])
        refreshes = _hold(authed_page, "**/api/servers/emby-1/refresh-libraries")
        tests = _hold(authed_page, "**/api/servers/emby-1/test-connection")
        _open_edit(authed_page, app_url, emby["id"])
        _tab(authed_page, "libraries")
        authed_page.locator("#editRefreshLibrariesBtn").click()
        _tab(authed_page, "general")
        authed_page.locator("#editTestConnectionBtn").click()
        wait_until(authed_page, lambda: refreshes and tests)
        _switch_to(authed_page, jellyfin["id"])
        # What a refresh of the first server's libraries would now read back.
        renamed = _server("emby", libraries=[{"id": "9", "name": "OnlyEmby", "kind": "movie", "enabled": True}])
        authed_page.route("**/api/servers/emby-1", lambda route: _fulfill_json(route, renamed))

        _fulfill_json(refreshes[0], {"ok": True})
        _fulfill_json(tests[0], {"ok": False, "message": "FIRST SERVER'S RESULT"})
        settle(authed_page)

        expect(authed_page.locator("#editLibraryList")).not_to_contain_text("OnlyEmby")
        expect(authed_page.locator("#editTestConnectionResult")).to_have_text("")

    def test_folder_browse_in_the_edit_dialog_counts_as_a_change(self, authed_page: Page, app_url: str) -> None:
        authed_page.add_init_script(
            "document.addEventListener('DOMContentLoaded', () => { window.openFolderPicker = (s, pick) => pick('/picked'); })"
        )
        server = _server("plex")
        _mock_api(authed_page, [server])
        _open_edit(authed_page, app_url, server["id"])
        _tab(authed_page, "paths")
        expect(authed_page.locator("#editServerSave")).to_be_disabled()

        authed_page.locator(".pm-browse").first.click()

        expect(authed_page.locator(".pm-local").first).to_have_value("/picked")
        expect(authed_page.locator("#editServerSave")).to_be_enabled()

    @pytest.mark.parametrize(
        ("registered", "schedules", "title"),
        [
            (True, [], "Webhook registered"),
            (
                False,
                [{"id": "s1", "enabled": True, "config": {"job_type": "recently_added"}}],
                "Recently added scan active",
            ),
            (False, [], "Nothing set up yet"),
        ],
        ids=["webhook", "scan", "neither"],
    )
    def test_automation_dot_follows_the_state_of_the_webhook_and_scan_badges(
        self, authed_page: Page, app_url: str, registered: bool, schedules: list, title: str
    ) -> None:
        server = _server("plex")
        _mock_api(authed_page, [server])
        authed_page.route(
            "**/api/settings/plex_webhook/status*",
            lambda route: _fulfill_json(route, {"registered_in_plex": registered}),
        )
        authed_page.route("**/api/schedules", lambda route: _fulfill_json(route, {"schedules": schedules}))

        _open_edit(authed_page, app_url, server["id"])

        expect(authed_page.locator("#recentlyAddedStatusBadge")).not_to_have_attribute("data-state", "checking")
        expect(authed_page.locator("#plexWebhookStatusBadge")).not_to_have_attribute("data-state", "checking")
        expect(authed_page.locator("#editAutomationTabDot")).to_have_attribute("title", title)

    def test_phone_sheet_is_full_screen_and_usable_when_viewport_is_390(self, authed_page: Page, app_url: str) -> None:
        authed_page.set_viewport_size(PHONE)
        server = _server("plex")
        _mock_api(authed_page, [server])
        _open_edit(authed_page, app_url, server["id"])

        content = authed_page.locator("#editServerModal .modal-content").bounding_box()
        assert content is not None
        assert content["width"] >= 389 and content["height"] >= 843, content
        rail = authed_page.locator("#editServerModal .sm-rail")
        assert rail.evaluate("el => el.scrollWidth > el.clientWidth"), "the tab strip should scroll sideways"
        assert authed_page.evaluate("document.documentElement.scrollWidth") <= PHONE["width"]
        first_tab = authed_page.locator("#editServerModal .sm-rail .nav-link").first.bounding_box()
        assert first_tab is not None and first_tab["height"] >= 44, first_tab

        save = authed_page.locator("#editServerSave").bounding_box()
        cancel = authed_page.locator("#editServerCancel").bounding_box()
        assert save is not None and cancel is not None
        assert abs(save["width"] - cancel["width"]) <= 2, "the footer buttons should be equal width"
        assert save["y"] + save["height"] <= PHONE["height"]

        for tab in ("health", "processing", "libraries", "paths", "excludes", "automation"):
            _tab(authed_page, tab)
            assert authed_page.evaluate("document.documentElement.scrollWidth") <= PHONE["width"], tab
            pane_ok = authed_page.locator("#editServerModal .sm-panes").evaluate(
                "el => el.scrollWidth <= el.clientWidth + 1"
            )
            assert pane_ok, f"the {tab} pane scrolls sideways at 390px"
            # The pane clips what overflows it, so check the controls themselves stay inside the sheet.
            clipped = authed_page.evaluate(
                """() => [...document.querySelectorAll('#editServerModal .tab-pane.active input, #editServerModal .tab-pane.active select, #editServerModal .tab-pane.active table')]
                    .filter(el => el.offsetParent !== null && el.type !== 'hidden' && el.type !== 'checkbox' && el.type !== 'radio')
                    .filter(el => el.getBoundingClientRect().right > window.innerWidth)
                    .map(el => el.id || el.className)"""
            )
            assert clipped == [], f"controls run off the {tab} pane at 390px: {clipped}"

        _tab(authed_page, "paths")
        expect(authed_page.locator(".pm-remote").first).to_be_visible()
        expect(authed_page.locator("#edit-tab-paths .sm-cell-lab").first).to_be_visible()
        expect(authed_page.locator("#editPathMappingsTable thead")).to_be_hidden()

    @pytest.mark.parametrize("enabled", [False, True], ids=["saved_off", "switched_off_in_the_dialog"])
    def test_phone_sheet_stays_on_screen_when_the_server_is_off(
        self, authed_page: Page, app_url: str, enabled: bool
    ) -> None:
        authed_page.set_viewport_size(PHONE)
        server = _server("plex", enabled=enabled)
        _mock_api(authed_page, [server])
        _open_edit(authed_page, app_url, server["id"])

        if enabled:
            authed_page.locator("#editServerEnabled").uncheck()

        expect(authed_page.locator("#editServerModal")).to_be_visible()
        expect(authed_page.locator("#editServerSave")).to_be_visible()

    def test_switching_a_server_off_shows_the_note_and_leaves_the_pane_text_alone(
        self, authed_page: Page, app_url: str
    ) -> None:
        server = _server("plex")
        _mock_api(authed_page, [server])
        _open_edit(authed_page, app_url, server["id"])
        panes = authed_page.locator("#editServerModal .sm-panes")
        style = "el => { const s = getComputedStyle(el); return [s.fontSize, s.fontWeight, s.color]; }"
        while_on = panes.evaluate(style)

        authed_page.locator("#editServerEnabled").uncheck()

        expect(authed_page.locator("#editServerPausedNote")).to_be_visible()
        assert panes.evaluate(style) == while_on

    def test_section_select_follows_the_tab_strip_when_tabs_change_on_a_phone(
        self, authed_page: Page, app_url: str
    ) -> None:
        authed_page.set_viewport_size(PHONE)
        server = _server("emby")
        _mock_api(authed_page, [server])
        _open_edit(authed_page, app_url, server["id"])
        _tab(authed_page, "libraries")
        expect(authed_page.locator("#editServerSectionSelect")).to_have_value("edit-tab-libraries")
        authed_page.locator("#editServerSectionSelect").select_option("edit-tab-paths")
        expect(authed_page.locator("#edit-tab-paths")).to_be_visible()
        expect(authed_page.locator('#editServerModal [data-bs-target="#edit-tab-paths"]')).to_have_class(
            re.compile(r"\bactive\b")
        )

    def test_tab_badges_show_counts_when_the_server_has_libraries_rules_and_mappings(
        self, authed_page: Page, app_url: str
    ) -> None:
        server = _server("plex")
        _mock_api(authed_page, [server])
        _open_edit(authed_page, app_url, server["id"])
        expect(authed_page.locator("#editLibrariesTabBadge")).to_have_text("3/3")
        expect(authed_page.locator("#editPathsTabBadge")).to_have_text("1")
        expect(authed_page.locator("#editExcludesTabBadge")).to_have_text("1")
        _tab(authed_page, "libraries")
        authed_page.locator("#editLibraryList .edit-lib-toggle[data-id='2']").uncheck()
        expect(authed_page.locator("#editLibrariesTabBadge")).to_have_text("2/3")


# ---------------------------------------------------------------------------
# Add flow: every vendor end to end, auth panels, Quick Connect states
# ---------------------------------------------------------------------------


class TestEditModalShowsWhatIsTrue:
    def test_a_failed_readiness_check_is_unavailable_and_nothing_says_healthy(
        self, authed_page: Page, app_url: str
    ) -> None:
        _mock_api(authed_page, [_server("emby")])
        _answer_readiness(authed_page, {"ok": False, "error": "Emby refused the request"})
        _open_edit(authed_page, app_url, "emby-1")
        _tab(authed_page, "health")

        expect(authed_page.locator("#editReadinessBadge")).to_have_text("Unavailable")
        expect(authed_page.locator("#editReadinessBody")).to_contain_text("Emby refused the request")
        expect(authed_page.locator("#editServerStatusPill")).to_be_hidden()
        expect(authed_page.locator("#serverSummaryStatus")).to_contain_text("Couldn't check setup health")
        expect(authed_page.locator("#server-health-note-emby-1")).to_have_text("")

    def test_the_header_says_unreachable_when_the_reachable_check_fails(self, authed_page: Page, app_url: str) -> None:
        _mock_api(authed_page, [_server("emby")])
        _answer_readiness(authed_page, _readiness_of(_row("reachable", "critical", actions={}), section="connection"))
        _open_edit(authed_page, app_url, "emby-1")

        expect(authed_page.locator("#editServerStatusPill")).to_contain_text("Unreachable")

    def test_fix_all_leaves_out_dismissed_checks_but_keeps_a_dismissed_critical_one(
        self, authed_page: Page, app_url: str
    ) -> None:
        _mock_api(authed_page, [_server("emby")])
        _answer_readiness(authed_page, _readiness_of(_row("skipme", dismissed=True)))
        _open_edit(authed_page, app_url, "emby-1")
        _tab(authed_page, "health")
        expect(authed_page.locator("#editReadinessBadge")).to_have_text("Ready")
        expect(authed_page.locator("#editReadinessFixControls")).to_be_hidden()

        _answer_readiness(
            authed_page,
            _readiness_of(_row("skipme", dismissed=True), _row("takeme"), _row("urgent", "critical", dismissed=True)),
        )
        authed_page.locator("#editReadinessRecheckBtn").click()
        authed_page.locator("#editReadinessFixAllBtn").click()

        plan = authed_page.locator("#readinessFixPlanList")
        expect(plan.locator("li")).to_have_count(2)
        expect(plan).to_contain_text("takeme")
        expect(plan).to_contain_text("urgent")
        expect(plan).not_to_contain_text("skipme")

    def test_fix_all_never_applies_a_check_that_only_offers_the_opposite_action(
        self, authed_page: Page, app_url: str
    ) -> None:
        _mock_api(authed_page, [_server("emby")])
        _answer_readiness(authed_page, _readiness_of(_row("a", actions={"disable": {"action": "uninstall_plugin"}})))
        _open_edit(authed_page, app_url, "emby-1")
        _tab(authed_page, "health")

        row = authed_page.locator("#editReadinessBody .rd-row")
        expect(row).to_contain_text("Disable (override)")
        expect(row).not_to_contain_text("Apply recommended")
        expect(authed_page.locator("#editReadinessFixControls")).to_be_hidden()

    def test_the_fix_plan_reads_cancel_again_after_an_earlier_apply(self, authed_page: Page, app_url: str) -> None:
        _mock_api(authed_page, [_server("emby")])
        _answer_readiness(authed_page, _readiness_of(_row("a")))
        authed_page.route("**/health-check/apply", lambda route: _fulfill_json(route, {"ok": False, "error": "nope"}))
        _open_edit(authed_page, app_url, "emby-1")
        _tab(authed_page, "health")
        cancel = authed_page.locator("#readinessFixPlanCancelBtn")

        watch_modal_shown(authed_page, "readinessFixPlanModal")
        authed_page.locator("#editReadinessFixAllBtn").click()
        expect_modal_shown(authed_page, "readinessFixPlanModal")
        authed_page.locator("#readinessFixPlanApplyBtn").click()
        expect(cancel).to_have_text("Close")
        cancel.click()
        expect(authed_page.locator("#readinessFixPlanModal")).to_be_hidden()
        authed_page.locator("#editReadinessFixAllBtn").click()

        expect(cancel).to_have_text("Cancel")
        expect(cancel).to_be_enabled()

    def test_a_dismissed_check_is_listed_under_its_own_heading(self, authed_page: Page, app_url: str) -> None:
        _mock_api(authed_page, [_server("emby")])
        _answer_readiness(authed_page, _readiness_of(_row("skipme", dismissed=True), _row("fine", ok=True)))
        _open_edit(authed_page, app_url, "emby-1")
        _tab(authed_page, "health")

        expect(authed_page.locator("#editReadinessBody")).to_contain_text("Dismissed (1)")

    def test_a_row_fixed_in_this_app_has_a_tooltip_about_no_node(self, authed_page: Page, app_url: str) -> None:
        _mock_api(authed_page, [_server("emby")])
        _answer_readiness(authed_page, _readiness_of(_row("v", fix_where="app", actions={})))
        _open_edit(authed_page, app_url, "emby-1")
        _tab(authed_page, "health")

        badge = authed_page.locator("#editReadinessBody .rd-title .badge")
        expect(badge).to_have_text("Fix in this app")
        title = badge.get_attribute("title") or badge.get_attribute("data-bs-original-title")
        assert title == "This isn't changed in Emby. Follow the instructions below."

    def test_only_an_in_app_help_address_becomes_a_link(self, authed_page: Page, app_url: str) -> None:
        _mock_api(authed_page, [_server("emby")])
        _answer_readiness(
            authed_page,
            _readiness_of(
                _row("v", actions={}, help_url="/settings#section-gpu"),
                _row("w", actions={}, help_url="https://elsewhere.invalid/"),
            ),
        )
        _open_edit(authed_page, app_url, "emby-1")
        _tab(authed_page, "health")

        links = authed_page.locator("#editReadinessBody .rd-main a")
        expect(links).to_have_text(["Open"])
        expect(links).to_have_attribute("href", "/settings#section-gpu")

    def test_a_tooltip_open_on_a_row_goes_when_the_rows_are_redrawn(self, authed_page: Page, app_url: str) -> None:
        _mock_api(authed_page, [_server("emby")])
        _answer_readiness(authed_page, _readiness_of(_row("a")))
        _open_edit(authed_page, app_url, "emby-1")
        _tab(authed_page, "health")
        authed_page.locator("#editReadinessBody .rd-title .info-icon").first.hover()
        expect(authed_page.locator(".tooltip")).to_have_count(1)

        with authed_page.expect_response("**/previews-readiness"):
            # From the script, so the pointer stays on the row's icon.
            authed_page.evaluate("document.getElementById('editReadinessRecheckBtn').click()")
        settle(authed_page)

        orphans = (
            "[...document.querySelectorAll('.tooltip')]"
            '.filter(t => !document.querySelector(`[aria-describedby="${t.id}"]`)).length'
        )
        authed_page.wait_for_function(f"() => {orphans} === 0")

    def test_each_fix_action_posts_its_own_path_and_body(self, authed_page: Page, app_url: str) -> None:
        libs = ["1"]
        typed = {"kind": "type", "phrase": "YES", "body": "b"}
        cases: list[tuple[dict, str, dict]] = [
            ({"action": "apply_flag", "args": {"flag": "f", "value": False}}, "health-check/apply",
             {"set": [{"flag": "f", "value": False, "library_ids": None}]}),
            ({"action": "apply_flag", "args": {"flag": "f", "value": True, "library_ids": libs}, "confirm": typed},
             "health-check/apply",
             {"set": [{"flag": "f", "value": True, "library_ids": libs}], "confirm": {"f": "YES"}}),
            ({"action": "install_plugin"}, "install-plugin", {}),
            ({"action": "update_plugin"}, "install-plugin", {}),
            ({"action": "uninstall_plugin"}, "uninstall-plugin", {}),
            ({"action": "sync_trickplay_options"}, "trickplay-fix-all", {"install_plugin": False}),
            ({"action": "set_vendor_extraction", "args": {"scan_extraction": False}}, "vendor-extraction",
             {"scan_extraction": False}),
            ({"action": "set_vendor_extraction", "args": {"scan_extraction": True, "library_ids": libs}},
             "vendor-extraction", {"scan_extraction": True, "library_ids": libs}),
            ({"action": "turn_on_plex_library_markers", "args": {"library_id": 2, "prefs": ["a"]}},
             "plex-library-markers", {"library_id": "2", "prefs": ["a"]}),
            ({"action": "set_plex_detection_never", "args": {"types": ["intro"]}}, "plex-marker-detection",
             {"types": ["intro"]}),
            ({"action": "set_plex_loudness_never"}, "plex-loudness-analysis", {}),
            ({"action": "set_plex_loudness_library_off", "args": {"library_ids": libs}},
             "plex-loudness-library-analysis", {"library_ids": libs}),
            ({"action": "set_plex_voice_never"}, "plex-voice-activity", {}),
            ({"action": "set_plex_voice_library_off"}, "plex-voice-library-activity", {"library_ids": []}),
            ({"action": "set_plex_jobs_for_previews"}, "plex-scheduled-jobs", {}),
            ({"action": "set_scheduled_trickplay", "args": {"enabled": 0}}, "scheduled-trickplay", {"enabled": False}),
        ]  # fmt: skip
        sent: list[tuple[str, dict]] = []

        def answer(route: Route) -> None:
            sent.append((route.request.url.split("/servers/emby-1/")[1], route.request.post_data_json))
            _fulfill_json(route, {"ok": True})

        _mock_api(authed_page, [_server("emby")])
        for _action, path, _body in cases:
            authed_page.route(f"**/api/servers/emby-1/{path}", answer)
        rows = [_row(f"c{i}", actions={"enable": action}, bulk=True) for i, (action, _, _) in enumerate(cases)]
        _answer_readiness(authed_page, _readiness_of(*rows))
        _open_edit(authed_page, app_url, "emby-1")
        _tab(authed_page, "health")

        watch_modal_shown(authed_page, "readinessFixPlanModal")
        authed_page.locator("#editReadinessFixAllBtn").click()
        expect_modal_shown(authed_page, "readinessFixPlanModal")
        authed_page.locator("#readinessFixPlanApplyBtn").click()

        expect(authed_page.locator("#readinessFixPlanResults")).to_contain_text(f"{len(cases)}/{len(cases)} applied")
        assert sent == [(path, body) for _, path, body in cases]

    def test_check_again_works_after_the_first_webhook_check_failed(self, authed_page: Page, app_url: str) -> None:
        _mock_api(authed_page, [_server("emby")])
        asked: list[str] = []

        def info(route: Route) -> None:
            asked.append(route.request.url)
            if len(asked) == 1:
                _fulfill_json(route, {"error": "nope"}, status=500)
            else:
                _fulfill_json(route, {"webhook_url": "http://hook.invalid/emby", "contact": {}, "plugin": {}})

        authed_page.route("**/api/settings/*_webhook/info*", info)
        _open_edit(authed_page, app_url, "emby-1")
        _tab(authed_page, "automation")
        status = authed_page.locator("#editVendorWebhookStatusText")
        expect(status).to_contain_text("Couldn't check the webhook: nope")

        authed_page.locator("#editVendorWebhookRecheckBtn").click()

        expect(authed_page.locator("#editVendorWebhookUrl")).to_have_value("http://hook.invalid/emby")
        expect(authed_page.locator("#editVendorWebhookStatusPill")).to_have_text("No webhook yet")

    def test_refresh_libraries_keeps_an_unsaved_previews_switch(self, authed_page: Page, app_url: str) -> None:
        _mock_api(authed_page, [_server("emby")])
        _open_edit(authed_page, app_url, "emby-1")
        _tab(authed_page, "libraries")
        toggle = authed_page.locator(".edit-lib-toggle").first
        toggle.uncheck(force=True)

        with authed_page.expect_response("**/api/servers/emby-1/refresh-libraries"):
            authed_page.locator("#editRefreshLibrariesBtn").click()
        expect(authed_page.locator("#editRefreshLibrariesBtn")).to_be_enabled()
        settle(authed_page)

        expect(toggle).not_to_be_checked()

    def test_each_plex_server_shows_its_own_webhook_address(self, authed_page: Page, app_url: str) -> None:
        _mock_api(authed_page, [_server("plex", "plex-a"), _server("plex", "plex-b", name="Second Plex")])

        def status(route: Route) -> None:
            server_id = route.request.url.split("server_id=")[-1]
            _fulfill_json(route, {"registered_in_plex": server_id == "plex-a", "public_url": f"http://{server_id}"})

        authed_page.route("**/api/settings/plex_webhook/status*", status)
        _open_edit(authed_page, app_url, "plex-a")
        expect(authed_page.locator("#plexWebhookPublicUrl")).to_have_value("http://plex-a")
        # An address typed for this server is not carried to the next one either.
        _tab(authed_page, "automation")
        authed_page.locator("#plexWebhookPublicUrl").fill("http://typed-for-the-first")
        authed_page.locator("#editServerModal .btn-close").first.click()
        expect(authed_page.locator("#editServerModal")).to_be_hidden()

        watch_modal_shown(authed_page, "editServerModal")
        authed_page.locator(".edit-server-btn[data-id='plex-b']").click()
        expect_modal_shown(authed_page, "editServerModal")

        expect(authed_page.locator("#plexWebhookPublicUrl")).to_have_value("http://plex-b")
        expect(authed_page.locator("#plexWebhookStatusBadge")).to_have_text("Not registered")

    def test_a_failed_webhook_registration_keeps_its_reason_after_the_status_reload(
        self, authed_page: Page, app_url: str
    ) -> None:
        _mock_api(authed_page, [_server("plex")])
        authed_page.route(
            "**/api/settings/plex_webhook/register",
            lambda route: _fulfill_json(route, {"error": "Plex refused the address"}, status=502),
        )
        _open_edit(authed_page, app_url, "plex-1")
        _tab(authed_page, "automation")
        expect(authed_page.locator("#plexWebhookStatusBadge")).to_have_text("Not registered")

        with authed_page.expect_response("**/api/settings/plex_webhook/status*"):
            authed_page.locator("#plexWebhookRegisterBtn").click()
        settle(authed_page)

        expect(authed_page.locator("#plexWebhookError")).to_have_text("Plex refused the address")

    def test_scan_all_now_counts_and_runs_only_the_schedules_that_are_on(self, authed_page: Page, app_url: str) -> None:
        _mock_api(authed_page, [_server("plex")])
        schedules = [
            {
                "id": schedule_id,
                "name": schedule_id,
                "enabled": enabled,
                "server_id": "plex-1",
                "config": {"job_type": "recently_added", "lookback_hours": 24},
                "trigger_type": "interval",
                "trigger_value": "60",
            }
            for schedule_id, enabled in (("on", True), ("off", False))
        ]
        authed_page.route("**/api/schedules", lambda route: _fulfill_json(route, {"schedules": schedules}))
        ran: list[str] = []

        def run(route: Route) -> None:
            ran.append(route.request.url.split("/schedules/")[1])
            _fulfill_json(route, {"success": True})

        authed_page.route("**/api/schedules/*/run", run)
        _open_edit(authed_page, app_url, "plex-1")
        _tab(authed_page, "automation")
        expect(authed_page.locator("#recentlyAddedStatusBadge")).to_have_text("1 schedule active")

        authed_page.locator("#recentlyAddedScanNowBtn").click()

        expect(authed_page.locator("#recentlyAddedScanResult")).to_contain_text("Started 1 scan.")
        assert ran == ["on/run"]


class TestAddFlow:
    def test_plex_add_sends_the_test_and_create_payloads_when_a_manual_token_is_used(
        self, authed_page: Page, app_url: str
    ) -> None:
        captured = _mock_api(authed_page, [_server("emby")])
        open_add_server(authed_page, app_url)
        rail = authed_page.locator("#addServerProgress")
        expect(rail.locator("[data-step='type']")).to_have_class(re.compile(r"\bon\b"))

        authed_page.locator('.server-type-btn[data-type="plex"]').click()
        expect(authed_page.locator("#serverModalTitle")).to_have_text("Add Plex server")
        expect(rail.locator("[data-step='connect']")).to_have_class(re.compile(r"\bon\b"))
        expect(rail.locator("[data-step='type']")).to_have_class(re.compile(r"\bdone\b"))
        expect(authed_page.locator("#plexOAuthStart")).to_be_visible()
        authed_page.locator("#serverUrl").fill("http://plex.lan:32400")
        authed_page.locator("#serverName").fill("Home Plex")
        authed_page.locator("#auth-fields-token-plex summary").click()
        authed_page.locator("#plexToken").fill("plex-token")
        authed_page.locator("#plexConfigFolder").fill("/config/plex")
        authed_page.locator("#step-connect-test").click()

        expect(authed_page.locator("#connectResult")).to_contain_text("Connected to", timeout=5000)
        expect(authed_page.locator("#connectResult")).to_contain_text("Home Server")
        expect(rail.locator("[data-step='result']")).to_have_class(re.compile(r"\bon\b"))
        expected = {
            "type": "plex",
            "name": "Home Plex",
            "url": "http://plex.lan:32400",
            "verify_ssl": True,
            "auth": {"method": "token", "token": "plex-token"},
            # No frame_interval: the app fills in the thumbnail interval set in Settings.
            "output": {"adapter": "plex_bundle", "plex_config_folder": "/config/plex"},
        }
        assert captured["tests"] == [expected]
        with authed_page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/api/servers")):
            authed_page.locator("#step-result-save").click()
        assert captured["posts"] == [expected]
        expect(authed_page.locator("#addServerModal")).to_be_hidden(timeout=5000)

    def test_plex_sign_in_says_to_allow_pop_ups_when_the_browser_blocks_the_window(
        self, authed_page: Page, app_url: str
    ) -> None:
        _mock_api(authed_page, [_server("emby")])
        pins: list[str] = []
        authed_page.route("**/api/plex/auth/pin", lambda route: pins.append(route.request.method) or route.abort())
        authed_page.add_init_script("window.open = () => null;")
        open_add_server(authed_page, app_url)
        authed_page.locator('.server-type-btn[data-type="plex"]').click()

        authed_page.locator("#plexOAuthStart").click()

        expect(authed_page.locator("#addServerModal")).to_contain_text("Allow pop-ups for this page")
        expect(authed_page.locator("#plexOAuthStart")).to_be_enabled()
        assert pins == []

    def test_emby_add_sends_the_test_and_create_payloads_when_a_login_is_used(
        self, authed_page: Page, app_url: str
    ) -> None:
        captured = _mock_api(authed_page, [_server("plex")])
        authed_page.route(
            "**/api/servers/auth/emby/password",
            lambda route: _fulfill_json(route, {"ok": True, "access_token": "emby-tok", "user_id": "emby-user"}),
        )
        open_add_server(authed_page, app_url)
        authed_page.locator('.server-type-btn[data-type="emby"]').click()
        expect(authed_page.locator('label[for="auth-quick"]')).to_be_hidden()
        expect(authed_page.locator("#auth-pw")).to_be_checked()
        authed_page.locator("#serverUrl").fill("http://emby.lan:8096")
        authed_page.locator("#serverName").fill("Home Emby")
        authed_page.locator("#authUsername").fill("admin")
        authed_page.locator("#authPassword").fill("hunter2")
        authed_page.locator("#step-connect-test").click()
        expect(authed_page.locator("#connectResult")).to_contain_text("Connected to", timeout=5000)
        expected = {
            "type": "emby",
            "name": "Home Emby",
            "url": "http://emby.lan:8096",
            "verify_ssl": True,
            "auth": {"method": "password", "access_token": "emby-tok", "user_id": "emby-user"},
        }
        assert captured["tests"] == [expected]
        with authed_page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/api/servers")):
            authed_page.locator("#step-result-save").click()
        assert captured["posts"] == [expected]

    def test_jellyfin_add_sends_the_test_and_create_payloads_when_quick_connect_is_approved(
        self, authed_page: Page, app_url: str
    ) -> None:
        captured = _mock_api(authed_page, [_server("plex")])
        polls = {"n": 0}

        def poll(route: Route) -> None:
            polls["n"] += 1
            _fulfill_json(route, {"ok": True, "authenticated": polls["n"] >= 2, "message": "Pending"})

        authed_page.route(
            "**/api/servers/auth/jellyfin/quick-connect/initiate",
            lambda route: _fulfill_json(route, {"ok": True, "code": "482913", "secret": "qc-secret"}),
        )
        authed_page.route("**/api/servers/auth/jellyfin/quick-connect/poll", poll)
        authed_page.route(
            "**/api/servers/auth/jellyfin/quick-connect/exchange",
            lambda route: _fulfill_json(
                route, {"ok": True, "access_token": "jf-token", "user_id": "jf-user", "server_name": "Jellyfin"}
            ),
        )
        authed_page.add_init_script("window.open = () => ({ closed: false, close() {}, location: {} });")
        open_add_server(authed_page, app_url)
        authed_page.locator('.server-type-btn[data-type="jellyfin"]').click()
        expect(authed_page.locator("#auth-quick")).to_be_checked()
        expect(authed_page.locator("#auth-jellyfin-trickplay-note")).to_be_visible()
        authed_page.locator("#serverUrl").fill("http://jf.lan:8096")
        authed_page.locator("#serverName").fill("Home Jellyfin")

        authed_page.locator("#quickConnectStart").click()
        code = authed_page.locator("#quickConnectCode")
        expect(code).to_contain_text("482913")
        expect(code).to_contain_text("Waiting for approval")
        expect(code).to_contain_text("Approved", timeout=10000)
        authed_page.locator("#step-connect-test").click()
        expect(authed_page.locator("#connectResult")).to_contain_text("Connected to", timeout=5000)
        expected = {
            "type": "jellyfin",
            "name": "Home Jellyfin",
            "url": "http://jf.lan:8096",
            "verify_ssl": True,
            "auth": {"method": "quick_connect", "access_token": "jf-token", "user_id": "jf-user"},
        }
        assert captured["tests"] == [expected]
        with authed_page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/api/servers")):
            authed_page.locator("#step-result-save").click()
        assert captured["posts"] == [expected]

    def test_emby_add_sends_verify_ssl_off_everywhere_when_the_https_switch_is_turned_off(
        self, authed_page: Page, app_url: str
    ) -> None:
        captured = _mock_api(authed_page, [_server("plex")])
        sign_ins: list[dict] = []

        def sign_in(route: Route) -> None:
            sign_ins.append(route.request.post_data_json)
            _fulfill_json(route, {"ok": True, "access_token": "emby-tok", "user_id": "emby-user"})

        authed_page.route("**/api/servers/auth/emby/password", sign_in)
        open_add_server(authed_page, app_url)
        authed_page.locator('.server-type-btn[data-type="emby"]').click()
        row = authed_page.locator("#serverVerifySslRow")
        authed_page.locator("#serverUrl").fill("http://emby.lan:8096")
        expect(row).to_be_hidden()
        authed_page.locator("#serverUrl").fill("https://emby.lan:8920")
        expect(row).to_be_visible()
        expect(authed_page.locator("#serverVerifySsl")).to_be_checked()
        authed_page.locator("#serverVerifySsl").uncheck()
        authed_page.locator("#serverName").fill("Home Emby")
        authed_page.locator("#authUsername").fill("admin")
        authed_page.locator("#authPassword").fill("hunter2")
        authed_page.locator("#step-connect-test").click()
        expect(authed_page.locator("#connectResult")).to_contain_text("Connected to", timeout=5000)

        assert sign_ins == [
            {"url": "https://emby.lan:8920", "username": "admin", "password": "hunter2", "verify_ssl": False}
        ]
        expected = {
            "type": "emby",
            "name": "Home Emby",
            "url": "https://emby.lan:8920",
            "verify_ssl": False,
            "auth": {"method": "password", "access_token": "emby-tok", "user_id": "emby-user"},
        }
        assert captured["tests"] == [expected]
        with authed_page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/api/servers")):
            authed_page.locator("#step-result-save").click()
        assert captured["posts"] == [expected]

    def test_add_keeps_verify_ssl_on_when_an_https_url_with_the_switch_off_becomes_http(
        self, authed_page: Page, app_url: str
    ) -> None:
        _mock_api(authed_page, [_server("plex")])
        open_add_server(authed_page, app_url)
        authed_page.locator('.server-type-btn[data-type="emby"]').click()
        authed_page.locator("#serverUrl").fill("https://emby.lan:8920")
        authed_page.locator("#serverVerifySsl").uncheck()
        authed_page.locator("#serverUrl").fill("http://emby.lan:8096")

        expect(authed_page.locator("#serverVerifySslRow")).to_be_hidden()
        expect(authed_page.locator("#serverVerifySsl")).to_be_checked()

    def test_jellyfin_auth_panel_follows_the_method_when_the_method_is_switched(
        self, authed_page: Page, app_url: str
    ) -> None:
        _mock_api(authed_page, [_server("plex")])
        open_add_server(authed_page, app_url)
        authed_page.locator('.server-type-btn[data-type="jellyfin"]').click()
        panels = {
            "quick": "#auth-fields-quick-connect",
            "pw": "#auth-fields-password",
            "key": "#auth-fields-api-key",
        }

        def only(visible: str) -> None:
            for name, selector in panels.items():
                if name == visible:
                    expect(authed_page.locator(selector)).to_be_visible()
                else:
                    expect(authed_page.locator(selector)).to_be_hidden()

        only("quick")
        authed_page.locator('label[for="auth-pw"]').click()
        only("pw")
        authed_page.locator('label[for="auth-key"]').click()
        only("key")
        authed_page.locator('label[for="auth-quick"]').click()
        only("quick")

    def test_api_key_can_be_shown_and_hidden_when_the_eye_button_is_used(self, authed_page: Page, app_url: str) -> None:
        _mock_api(authed_page, [_server("plex")])
        open_add_server(authed_page, app_url)
        authed_page.locator('.server-type-btn[data-type="emby"]').click()
        authed_page.locator('label[for="auth-key"]').click()
        field = authed_page.locator("#authApiKey")
        expect(field).to_have_attribute("type", "password")
        eye = authed_page.locator("#authApiKeyShow")
        expect(eye).to_have_attribute("aria-pressed", "false")
        eye.click()
        expect(field).to_have_attribute("type", "text")
        expect(eye).to_have_attribute("aria-pressed", "true")
        eye.click()
        expect(field).to_have_attribute("type", "password")
        expect(eye).to_have_attribute("aria-pressed", "false")

        # Opening the dialog again hides the key, and the button says so.
        eye.click()
        authed_page.locator("#addServerModal .btn-close").click()
        expect(authed_page.locator("#addServerModal")).to_be_hidden()
        authed_page.locator(".page-actions button").click()
        expect(authed_page.locator("#addServerModal")).to_be_visible()
        expect(field).to_have_attribute("type", "password")
        expect(eye).to_have_attribute("aria-pressed", "false")
        expect(eye.locator("i.bi-eye")).to_have_count(1)

    def test_quick_connect_card_walks_expired_retry_and_cancel_when_the_code_times_out(
        self, authed_page: Page, app_url: str
    ) -> None:
        _mock_api(authed_page, [_server("plex")])
        initiates = {"n": 0}

        def initiate(route: Route) -> None:
            initiates["n"] += 1
            _fulfill_json(route, {"ok": True, "code": f"CODE{initiates['n']}", "secret": "s"})

        authed_page.route("**/api/servers/auth/jellyfin/quick-connect/initiate", initiate)
        authed_page.route(
            "**/api/servers/auth/jellyfin/quick-connect/poll",
            lambda route: _fulfill_json(
                route,
                {
                    "ok": True,
                    "authenticated": False,
                    "message": "Quick Connect session not found: the secret may have expired",
                },
            ),
        )
        authed_page.add_init_script("window.open = () => ({ closed: false, close() {}, location: {} });")
        open_add_server(authed_page, app_url)
        authed_page.locator('.server-type-btn[data-type="jellyfin"]').click()
        authed_page.locator("#serverUrl").fill("http://jf.lan:8096")

        authed_page.locator("#quickConnectStart").click()
        code = authed_page.locator("#quickConnectCode")
        expect(code).to_contain_text("CODE1")
        expect(code).to_contain_text("Code expired", timeout=10000)
        expect(code.locator(".sm-qc-code")).to_have_css("text-decoration-line", "line-through")
        code.locator(".sm-qc-retry").click()
        expect(code).to_contain_text("CODE2")
        expect(code).to_contain_text("Waiting for approval")
        code.locator(".sm-qc-cancel").click()
        expect(code).to_be_hidden()
        expect(authed_page.locator("#quickConnectStart")).to_be_visible()

    @staticmethod
    def _start_add(page: Page, app_url: str, vendor: str) -> None:
        open_add_server(page, app_url)
        page.locator(f'.server-type-btn[data-type="{vendor}"]').click()
        page.locator("#serverUrl").fill("http://x.lan:8096")
        page.locator("#serverName").fill("Home")

    def _to_the_result_step(self, page: Page, app_url: str) -> None:
        self._start_add(page, app_url, "emby")
        page.locator('label[for="auth-key"]').click()
        page.locator("#authApiKey").fill("key")
        page.locator("#step-connect-test").click()
        expect(page.locator("#step-result-save")).to_be_visible()

    def test_a_missing_token_or_api_key_is_shown_where_it_is(self, authed_page: Page, app_url: str) -> None:
        _mock_api(authed_page, [_server("emby")])
        self._start_add(authed_page, app_url, "plex")

        authed_page.locator("#step-connect-test").click()

        # The token field sits in a folded section, which the message has to open.
        expect(authed_page.locator("#plexToken")).to_be_visible()
        expect(authed_page.locator("#plexToken")).to_be_focused()
        authed_page.locator("#step-connect-back").click()
        authed_page.locator('.server-type-btn[data-type="emby"]').click()
        authed_page.locator("#serverUrl").fill("http://x.lan:8096")
        authed_page.locator("#serverName").fill("Home")
        authed_page.locator('label[for="auth-key"]').click()
        authed_page.locator("#step-connect-test").click()
        expect(authed_page.locator("#auth-fields-api-key .invalid-feedback")).to_be_visible()

    def test_a_field_error_clears_each_time_and_is_gone_when_the_dialog_reopens(
        self, authed_page: Page, app_url: str
    ) -> None:
        _mock_api(authed_page, [_server("emby")])
        open_add_server(authed_page, app_url)
        authed_page.locator('.server-type-btn[data-type="emby"]').click()
        url_field = authed_page.locator("#serverUrl")
        red = re.compile(r"\bis-invalid\b")
        for _ in range(2):
            url_field.fill("")
            authed_page.locator("#step-connect-test").click()
            expect(url_field).to_have_class(red)
            url_field.press_sequentially("h")
            expect(url_field).not_to_have_class(red)

        url_field.fill("")
        authed_page.locator("#step-connect-test").click()
        expect(url_field).to_have_class(red)
        authed_page.locator("#addServerModal .btn-close").click()
        expect(authed_page.locator("#addServerModal")).to_be_hidden()
        watch_modal_shown(authed_page, "addServerModal")
        authed_page.locator("[data-bs-target='#addServerModal']:visible").first.click()
        expect_modal_shown(authed_page, "addServerModal")
        authed_page.locator('.server-type-btn[data-type="emby"]').click()

        expect(authed_page.locator("#step-connect .is-invalid")).to_have_count(0)

    @pytest.mark.parametrize("dialog", ["add", "edit"])
    def test_a_quick_connect_approval_that_arrives_after_cancel_is_not_used(
        self, authed_page: Page, app_url: str, dialog: str
    ) -> None:
        _mock_api(authed_page, [_server("jellyfin")])
        polls: list[Route] = []
        exchanges: list[dict] = []
        base = "**/api/servers/auth/jellyfin/quick-connect"
        authed_page.route(f"{base}/initiate", lambda r: _fulfill_json(r, {"ok": True, "secret": "s", "code": "482913"}))
        authed_page.route(f"{base}/poll", lambda r: polls.append(r))
        authed_page.route(f"{base}/exchange", lambda r: exchanges.append(r.request.post_data_json))
        authed_page.add_init_script("window.open = () => null;")
        if dialog == "add":
            self._start_add(authed_page, app_url, "jellyfin")
            authed_page.locator("#quickConnectStart").click()
            card = authed_page.locator("#quickConnectCode")
        else:
            _open_edit(authed_page, app_url, "jellyfin-1")
            authed_page.locator("#editCredToggle").click()
            authed_page.locator("#editReauthJfQcStart").click()
            card = authed_page.locator("#editReauthJfQcStatus")
        expect(card).to_contain_text("482913")
        for _ in range(100):
            if polls:
                break
            authed_page.wait_for_timeout(100)

        card.locator(".sm-qc-cancel").click()
        _fulfill_json(polls[0], {"ok": True, "authenticated": True})
        authed_page.wait_for_timeout(600)

        assert exchanges == []
        expect(card).to_be_hidden()

    def test_the_token_entered_last_is_the_one_tested(self, authed_page: Page, app_url: str) -> None:
        captured = _mock_api(authed_page, [_server("emby")])
        # Sign in with Plex without plex.tv: the PIN flow answers at once with a token.
        authed_page.add_init_script(
            "window.addEventListener('DOMContentLoaded', () => Object.assign(PlexAuth.prototype, {"
            " requestPin: async () => ({id: 1, auth_url: 'about:blank'}), openAuthWindow: () => ({closed: false, location: {}, close() {}}),"
            " pollForToken: async () => 'signed-in-token' }));"
        )
        authed_page.route("**/api/plex/servers", lambda r: _fulfill_json(r, {"servers": []}))
        self._start_add(authed_page, app_url, "plex")
        authed_page.locator("#auth-fields-token-plex summary").click()
        authed_page.locator("#plexToken").fill("older-token")

        authed_page.locator("#plexOAuthStart").click()

        expect(authed_page.locator("#plexDiscoveredList")).to_be_visible()
        expect(authed_page.locator("#plexToken")).to_have_value("")
        authed_page.locator("#plexToken").fill("pasted-token")
        authed_page.locator("#step-connect-test").click()
        expect(authed_page.locator("#connectResult")).to_contain_text("Connected to")
        assert captured["tests"][-1]["auth"]["token"] == "pasted-token"

    def test_a_double_click_on_save_server_sends_one_create(self, authed_page: Page, app_url: str) -> None:
        _mock_api(authed_page, [_server("emby")])
        creates: list[Route] = []
        authed_page.route(
            "**/api/servers",
            lambda r: creates.append(r) if r.request.method == "POST" else r.fallback(),
        )
        self._to_the_result_step(authed_page, app_url)

        authed_page.locator("#step-result-save").dblclick()
        authed_page.wait_for_timeout(500)

        assert len(creates) == 1
        _fulfill_json(creates[0], {"id": "new-1"}, status=201)
        expect(authed_page.locator("#addServerModal")).to_be_hidden()

    def test_a_rejected_save_shows_its_reason_on_the_last_step(self, authed_page: Page, app_url: str) -> None:
        _mock_api(authed_page, [_server("emby")])
        authed_page.route(
            "**/api/servers",
            lambda r: (
                _fulfill_json(r, {"error": "Plex config folder is missing"}, status=400)
                if r.request.method == "POST"
                else r.fallback()
            ),
        )
        self._to_the_result_step(authed_page, app_url)

        authed_page.locator("#step-result-save").click()

        expect(authed_page.locator("#step-result [role=alert]")).to_contain_text("Plex config folder is missing")
        expect(authed_page.locator("#addServerModal")).to_be_visible()

    def test_failed_test_connection_explains_the_problem_when_the_server_is_unreachable(
        self, authed_page: Page, app_url: str
    ) -> None:
        _mock_api(authed_page, [_server("plex")])
        authed_page.route(
            "**/api/servers/test-connection",
            lambda route: _fulfill_json(route, {"ok": False, "message": "Connection refused at the URL"}),
        )
        open_add_server(authed_page, app_url)
        authed_page.locator('.server-type-btn[data-type="emby"]').click()
        authed_page.locator('label[for="auth-key"]').click()
        authed_page.locator("#serverUrl").fill("http://emby.lan:8096")
        authed_page.locator("#serverName").fill("Home Emby")
        authed_page.locator("#authApiKey").fill("key")
        authed_page.locator("#step-connect-test").click()
        result = authed_page.locator("#connectResult")
        expect(result).to_contain_text("Couldn't connect", timeout=5000)
        expect(result).to_contain_text("Connection refused at the URL")
        expect(authed_page.locator("#serverModalSubtitle")).to_have_text("Fix the connection and try again")
        authed_page.locator("#step-result-back").click()
        expect(authed_page.locator("#step-connect")).to_be_visible()

    def test_a_refused_test_and_sign_in_show_the_apps_own_reason(self, authed_page: Page, app_url: str) -> None:
        _mock_api(authed_page, [_server("emby")])
        authed_page.route(
            "**/api/servers/test-connection",
            lambda r: _fulfill_json(r, {"error": "Authentication required"}, status=401),
        )
        authed_page.route(
            "**/api/servers/auth/emby/password",
            lambda r: _fulfill_json(r, {"error": "Rate limited"}, status=429),
        )
        self._start_add(authed_page, app_url, "emby")
        authed_page.locator("#authUsername").fill("a")

        authed_page.locator("#step-connect-test").click()
        expect(authed_page.locator("#connectFormError")).to_contain_text("Rate limited")

        authed_page.locator('label[for="auth-key"]').click()
        authed_page.locator("#authApiKey").fill("k")
        authed_page.locator("#step-connect-test").click()
        expect(authed_page.locator("#connectResult")).to_contain_text("Authentication required")

    def test_phone_add_flow_fits_the_screen_when_viewport_is_390(self, authed_page: Page, app_url: str) -> None:
        authed_page.set_viewport_size(PHONE)
        _mock_api(authed_page, [_server("plex")])
        open_add_server(authed_page, app_url)
        content = authed_page.locator("#addServerModal .modal-content").bounding_box()
        assert content is not None and content["width"] >= 389 and content["height"] >= 843, content
        authed_page.locator('.server-type-btn[data-type="jellyfin"]').click()
        expect(authed_page.locator("#step-connect-test")).to_be_in_viewport()
        assert authed_page.evaluate("document.documentElement.scrollWidth") <= PHONE["width"]
        assert authed_page.locator("#addServerModal .modal-body").evaluate("el => el.scrollWidth <= el.clientWidth + 1")


# ---------------------------------------------------------------------------
# Servers page: rows for one or two servers, a grid from three, quiet states
# ---------------------------------------------------------------------------


class TestServersPageLayouts:
    @pytest.mark.parametrize("count", [1, 2])
    def test_one_or_two_servers_render_as_rows_with_an_add_row_when_the_list_is_short(
        self, authed_page: Page, app_url: str, count: int
    ) -> None:
        servers = [_server("plex"), _server("emby")][:count]
        _mock_api(authed_page, servers)
        authed_page.goto(f"{app_url}/servers")
        expect(authed_page.locator("#serverList .srv-card")).to_have_count(count, timeout=10000)
        assert authed_page.locator("#serverList").get_attribute("class") == "srv-rows"
        assert authed_page.locator("#serverList .srv-card[data-layout='row']").count() == count
        expect(authed_page.locator("#serverList .srv-addrow")).to_have_count(1)
        expect(authed_page.locator("#serverList .srv-addtile")).to_have_count(0)
        expect(authed_page.locator("#serverSummary")).to_contain_text(f"{count} server")
        for server in servers:
            row = authed_page.locator(f".srv-card[data-id='{server['id']}']")
            expect(row.locator(".srv-lib-num")).to_have_text("3")
            expect(row.locator(".srv-r-sends")).to_contain_text("Previews")
            expect(row.locator(".srv-r-sends")).to_contain_text("Intro & Credits")
        plex_row = authed_page.locator(".srv-card[data-id='plex-1']")
        expect(plex_row.locator(".srv-r-sends")).to_contain_text("Loudness")
        expect(plex_row.locator(".srv-r-sends")).to_contain_text("Chapter thumbnails")
        authed_page.locator("#serverList .srv-addrow").click()
        expect(authed_page.locator("#addServerModal")).to_be_visible(timeout=5000)

    def test_five_servers_render_as_a_grid_with_an_add_tile_when_the_list_is_long(
        self, authed_page: Page, app_url: str
    ) -> None:
        servers = [
            _server("plex", "plex-1"),
            _server("jellyfin", "jf-1"),
            _server("jellyfin", "jf-2"),
            _server("emby", "emby-1"),
            _server("plex", "plex-2", enabled=False),
        ]
        _mock_api(authed_page, servers, unreachable=("jf-2",))
        authed_page.goto(f"{app_url}/servers")
        expect(authed_page.locator("#serverList .srv-card")).to_have_count(5, timeout=10000)
        assert authed_page.locator("#serverList").get_attribute("class") == "srv-grid"
        assert authed_page.locator("#serverList .srv-card[data-layout='row']").count() == 0
        expect(authed_page.locator("#serverList .srv-addtile")).to_have_count(1)
        expect(authed_page.locator("#server-error-jf-2")).to_contain_text("Connection refused", timeout=10000)
        expect(authed_page.locator(".srv-card[data-id='plex-2']")).to_have_class(re.compile(r"\boff\b"))
        expect(authed_page.locator("#serverSummary")).to_contain_text("5 servers")
        expect(authed_page.locator("#serverSummaryStatus")).to_contain_text("need", timeout=10000)

        offsets = authed_page.evaluate(
            """() => [...document.querySelectorAll('.srv-card')].map(card => {
                const top = card.getBoundingClientRect().top;
                return ['.srv-top', '.srv-host', '.srv-issue', '.srv-lib', '.srv-foot'].map(
                    sel => Math.round(card.querySelector(sel).getBoundingClientRect().top - top));
            })"""
        )
        assert len(offsets) == 5
        assert all(row == offsets[0] for row in offsets), offsets

    @pytest.mark.parametrize("count", [1, 2, 5])
    def test_page_has_no_horizontal_overflow_when_viewport_is_390(
        self, authed_page: Page, app_url: str, count: int
    ) -> None:
        authed_page.set_viewport_size(PHONE)
        servers = [
            _server("plex", "plex-1"),
            _server("emby", "emby-1"),
            _server("jellyfin", "jf-1"),
            _server("jellyfin", "jf-2"),
            _server("plex", "plex-2", enabled=False),
        ][:count]
        servers[0]["name"] = "A server with a very long name that must be truncated rather than overflow the card"
        _mock_api(authed_page, servers, unreachable=(servers[-1]["id"],) if count > 1 else ())
        authed_page.goto(f"{app_url}/servers")
        expect(authed_page.locator("#serverList .srv-card")).to_have_count(count, timeout=10000)
        assert authed_page.evaluate("document.documentElement.scrollWidth") <= PHONE["width"]
        for card in authed_page.locator("#serverList .srv-card").all():
            box = card.bounding_box()
            assert box is not None and box["x"] >= 0 and box["x"] + box["width"] <= PHONE["width"], box

    def test_enable_toggle_still_patches_and_dims_the_row_when_switched_off(
        self, authed_page: Page, app_url: str
    ) -> None:
        servers = [_server("plex")]
        captured = _mock_api(authed_page, servers)
        authed_page.goto(f"{app_url}/servers")
        toggle = authed_page.locator("#server-enabled-plex-1")
        expect(toggle).to_be_visible(timeout=10000)
        toggle.uncheck()
        expect(authed_page.locator(".srv-card[data-id='plex-1']")).to_have_class(re.compile(r"\boff\b"), timeout=5000)
        assert captured["patches"] == [{"enabled": False}]

    def test_health_pill_opens_the_modal_on_setup_health_when_clicked_in_a_row(
        self, authed_page: Page, app_url: str
    ) -> None:
        server = _server("jellyfin")
        _mock_api(authed_page, [server])
        authed_page.goto(f"{app_url}/servers")
        pill = authed_page.locator(".server-readiness-glyph").first
        expect(pill).to_contain_text("must fix", timeout=10000)
        watch_modal_shown(authed_page, "editServerModal")
        pill.click()
        expect(authed_page.locator("#editServerModal")).to_be_visible(timeout=5000)
        expect(authed_page.locator("#edit-tab-health")).to_be_visible(timeout=5000)

    def test_turning_a_server_back_on_brings_back_its_health(self, authed_page: Page, app_url: str) -> None:
        _mock_api(authed_page, [_server("emby", enabled=False)])
        _answer_readiness(authed_page, _readiness("plex"))
        authed_page.goto(f"{app_url}/servers")
        note = authed_page.locator("#server-health-note-emby-1")
        expect(note).to_have_text("Not checked while disabled")
        expect(authed_page.locator("#serverSummaryStatus")).to_have_text("All servers disabled")

        authed_page.locator(".server-enabled-toggle").check(force=True)

        expect(authed_page.locator("#server-readiness-emby-1")).to_be_visible()
        expect(note).to_have_text("Open to review and fix")

    def test_the_summary_waits_for_health_before_saying_anything_is_healthy(
        self, authed_page: Page, app_url: str
    ) -> None:
        _mock_api(authed_page, [_server("emby")])
        held: list[Route] = []
        authed_page.route("**/api/servers/*/previews-readiness", lambda r: held.append(r))
        authed_page.goto(f"{app_url}/servers")
        expect(authed_page.locator("#server-status-emby-1")).to_have_class(re.compile(r"\bok\b"))
        wait_until(authed_page, lambda: held)

        expect(authed_page.locator("#serverSummaryStatus")).to_have_text("Checking servers…")

    def test_empty_state_keeps_its_add_button_and_hides_the_summary_when_no_servers_exist(
        self, authed_page: Page, app_url: str
    ) -> None:
        _mock_api(authed_page, [])
        authed_page.goto(f"{app_url}/servers")
        expect(authed_page.locator("#serverList .srv-empty")).to_contain_text("No servers yet", timeout=10000)
        expect(authed_page.locator("#serverSummary")).to_be_empty()
