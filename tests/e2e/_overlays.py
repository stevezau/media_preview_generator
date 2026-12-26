"""The dashboard with its dialogs' data mocked, for the dialog and notification tests."""

from __future__ import annotations

import pytest
from playwright.sync_api import Page, Route

from ._helpers import expect_modal_shown, watch_modal_shown
from ._mocks import _fulfill_json, mock_dashboard_defaults, mock_media_servers_status, mock_servers_list

_SERVERS = [
    {"id": "plex-1", "name": "Home Plex", "type": "plex", "enabled": True, "status": "connected"},
    {"id": "jf-1", "name": "Home Jellyfin", "type": "jellyfin", "enabled": True, "status": "connected"},
]
_LIBRARIES = [
    {"id": "1", "name": "Movies", "type": "movie", "server_id": "plex-1", "server_name": "Home Plex"},
    {"id": "2", "name": "TV Shows", "type": "show", "server_id": "plex-1", "server_name": "Home Plex"},
    {"id": "1", "name": "Anime", "type": "show", "server_id": "jf-1", "server_name": "Home Jellyfin"},
]
_NOTIFICATIONS = {
    "notifications": [
        {
            "id": "vk",
            "severity": "warning",
            "title": "Vulkan GPU probe failed",
            "source": "vulkan_probe",
            "body_html": "<p>HDR previews use the CPU path.</p>",
        },
        {
            "id": "mnt",
            "severity": "error",
            "title": "Media folder not mounted",
            "body_html": "<p>/data/movies is empty.</p>",
            "permanent_dismissable": False,
        },
    ]
}


@pytest.fixture
def overlay_page(authed_page: Page, app_url: str) -> tuple[Page, list[dict]]:
    """The dashboard with servers, libraries and notifications mocked; every write is captured and answered."""
    page = authed_page
    mock_dashboard_defaults(page)
    mock_media_servers_status(page, servers=_SERVERS)
    mock_servers_list(page, servers=_SERVERS)
    page.route("**/api/libraries**", lambda route: _fulfill_json(route, {"libraries": _LIBRARIES}))
    page.route("**/api/system/notifications", lambda route: _fulfill_json(route, _NOTIFICATIONS))
    page.route("**/api/schedules", lambda route: _fulfill_json(route, {"schedules": []}))
    writes: list[dict] = []

    def capture(route: Route) -> None:
        request = route.request
        if request.method in {"POST", "PUT"} and "/api/system/notifications" not in request.url:
            writes.append({"url": request.url.split("/api/", 1)[1], "body": request.post_data_json})
            _fulfill_json(route, {"id": "created", "job_id": "created", "status": "pending"})
        else:
            route.fallback()

    page.route("**/api/**", capture)
    page.goto(f"{app_url}/")
    page.wait_for_function("libraries.length === 3")
    return page, writes


def _segment(page: Page, select_id: str, name: str):
    return page.locator(f"#{select_id} + .ov-seg").get_by_role("radio", name=name)


def _open_start(page: Page) -> None:
    watch_modal_shown(page, "newJobModal")
    page.locator('.dashboard-quick-card button:has-text("Start new job")').click()
    expect_modal_shown(page, "newJobModal")
