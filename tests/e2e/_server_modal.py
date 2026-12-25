"""The Servers page and its modals over a mocked API."""

from __future__ import annotations

from playwright.sync_api import Page, Route, expect

from tests.e2e._helpers import _libraries, expect_modal_shown, watch_modal_shown
from tests.e2e._mocks import _fulfill_json

CONFIRMED_AT = "2026-09-01T10:00:00+00:00"

URLS = {"plex": "http://plex.invalid:32400", "emby": "http://emby.invalid:8096", "jellyfin": "http://jf.invalid:8096"}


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


def _tab(page: Page, tab: str) -> None:
    page.locator(f'#editServerModal [data-bs-target="#edit-tab-{tab}"]').click()
    expect(page.locator(f"#edit-tab-{tab}")).to_be_visible(timeout=5000)
