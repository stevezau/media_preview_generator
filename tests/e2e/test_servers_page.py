"""E2E tests for the /servers page: its heading, Plex sign-in in Add server, the config folder picker and refresh.

test_server_modal_redesign.py covers the Add server dialog's vendor choice, controls and saved payloads.
"""

import pytest
import requests
from playwright.sync_api import Page, expect

from tests.e2e._helpers import expect_server_dialog
from tests.e2e._server_modal import _mock_api, _open_edit, _server, _tab

from ._helpers import expect_modal_shown, open_add_server, watch_modal_shown
from ._mocks import _fulfill_json, mock_servers_list, mock_servers_refresh_libraries

pytestmark = pytest.mark.e2e

_DISCOVERED = [
    {"name": "Kraken", "uri": "http://kraken:32400", "machine_id": "m-kraken", "owned": True},
    {"name": "Calypso 4k", "uri": "http://calypso:32400", "machine_id": "m-calypso", "owned": False},
]


def _sign_in_with_plex(page: Page, app_url: str, servers: list[dict], *, closed: bool = False) -> None:
    """Sign in to Plex from Add server, against a mocked plex.tv that approves at once and lists ``servers``.

    ``closed``: the user closes the sign-in window before plex.tv answers.
    """
    page.route(
        "**/api/plex/auth/pin",
        lambda route: _fulfill_json(route, {"id": 1, "code": "abcd", "auth_url": "https://plex.tv/auth"}),
    )
    page.route(
        "**/api/plex/auth/pin/1",
        lambda route: _fulfill_json(route, {"authenticated": True, "auth_token": "plex-tok"}),
    )
    page.route("**/api/plex/servers", lambda route: _fulfill_json(route, {"servers": servers}))
    page.add_init_script(f"window.open = () => ({{closed: {str(closed).lower()}, close() {{}}, location: {{}}}});")
    open_add_server(page, app_url)
    page.locator('.server-type-btn[data-type="plex"]').click()
    page.locator("#plexOAuthStart").click()


def test_servers_page_has_heading(authed_page: Page, app_url: str) -> None:
    authed_page.goto(f"{app_url}/servers")
    expect(authed_page.locator("h1")).to_have_text("Servers")


def test_a_discovered_plex_server_is_picked_one_at_a_time_and_fills_the_form(authed_page: Page, app_url: str) -> None:
    _sign_in_with_plex(authed_page, app_url, _DISCOVERED)
    picks = authed_page.locator("#plexDiscoveredServers input[name='plexDiscoveredPick']")
    expect(picks).to_have_count(2)
    for pick in picks.all():
        expect(pick).to_have_attribute("type", "radio")

    picks.nth(1).check()
    expect(authed_page.locator("#serverUrl")).to_have_value("http://calypso:32400")
    expect(authed_page.locator("#serverName")).to_have_value("Calypso 4k")

    picks.nth(0).check()
    expect(picks.nth(1)).not_to_be_checked()
    expect(authed_page.locator("#serverUrl")).to_have_value("http://kraken:32400")
    # A name the dialog filled in follows the pick.
    expect(authed_page.locator("#serverName")).to_have_value("Kraken")

    # A typed name is the user's to keep.
    authed_page.locator("#serverName").fill("Living room")
    picks.nth(1).check()
    expect(authed_page.locator("#serverUrl")).to_have_value("http://calypso:32400")
    expect(authed_page.locator("#serverName")).to_have_value("Living room")


def test_a_plex_account_with_no_servers_says_to_paste_a_token(authed_page: Page, app_url: str) -> None:
    _sign_in_with_plex(authed_page, app_url, [])
    expect(authed_page.locator("#plexDiscoveredServers")).to_have_text(
        "No Plex servers found on your account. Paste a Plex token below instead."
    )


def test_closing_the_plex_window_cancels_the_sign_in_without_an_error(authed_page: Page, app_url: str) -> None:
    _sign_in_with_plex(authed_page, app_url, _DISCOVERED, closed=True)

    button = authed_page.locator("#plexOAuthStart")
    expect(button).to_be_enabled(timeout=5000)
    expect(button).not_to_contain_text("Waiting for Plex")
    expect(authed_page.locator("#connectFormError")).to_be_hidden()
    expect(authed_page.locator("#plexDiscoveredList")).to_be_hidden()


def test_add_plex_modal_has_browse_button_next_to_config_folder(authed_page: Page, app_url: str) -> None:
    """The Add server dialog's Plex config folder field has a Browse button, as the Edit dialog's does."""
    open_add_server(authed_page, app_url)
    authed_page.locator('.server-type-btn[data-type="plex"]').click()
    expect(authed_page.locator("#plexConfigFolder")).to_be_visible()

    authed_page.locator("#plexConfigFolderBrowseBtn").click()

    expect(authed_page.locator("#folderPickerModal")).to_be_visible(timeout=2000)


def test_refresh_libraries_button_calls_endpoint(authed_page: Page, app_url: str) -> None:
    mock_servers_list(
        authed_page,
        servers=[
            {
                "id": "p1",
                "name": "Home",
                "type": "plex",
                "enabled": True,
                "url": "http://p",
                "libraries": [{"id": "1", "name": "Movies", "enabled": True}],
            }
        ],
    )
    called = mock_servers_refresh_libraries(authed_page, count=3)
    authed_page.goto(f"{app_url}/servers")
    expect(authed_page.locator("#serverList")).to_contain_text("Home", timeout=3000)

    with authed_page.expect_response(
        lambda r: r.request.method == "POST" and r.url.endswith("/refresh-libraries"), timeout=5000
    ):
        authed_page.locator(".refresh-libraries-btn").first.click()

    assert called and called[0].endswith("/api/servers/p1/refresh-libraries"), called


def test_refresh_libraries_says_which_new_libraries_are_off(authed_page: Page, app_url: str) -> None:
    server = {"id": "p1", "name": "Home", "type": "plex", "enabled": True, "url": "http://p", "libraries": []}
    mock_servers_list(authed_page, servers=[server])
    libraries = [{"id": "1", "name": "Movies", "enabled": True}, {"id": "2", "name": "Anime", "enabled": False}]
    authed_page.route(
        "**/api/servers/p1/refresh-libraries",
        lambda route: _fulfill_json(route, {"libraries": libraries, "new_libraries_off": ["2"]}),
    )
    authed_page.goto(f"{app_url}/servers")

    authed_page.locator(".refresh-libraries-btn").first.click()

    expect(authed_page.locator("#toastTitle")).to_have_text("A new library is off", timeout=5000)
    expect(authed_page.locator("#toastBody")).to_contain_text("Anime: turn on Previews")
    expect(authed_page.locator("#toastBody")).not_to_contain_text("Movies")


def test_escape_closes_the_fix_plan_and_leaves_the_edit_server_dialog_open(authed_page: Page, app_url: str) -> None:
    _mock_api(authed_page, [_server("jellyfin")])
    _open_edit(authed_page, app_url, "jellyfin-1")
    _tab(authed_page, "health")
    watch_modal_shown(authed_page, "readinessFixPlanModal")
    authed_page.locator("#editReadinessFixAllBtn").click()
    expect_modal_shown(authed_page, "readinessFixPlanModal")

    authed_page.keyboard.press("Escape")

    expect(authed_page.locator("#readinessFixPlanModal")).to_be_hidden()
    expect_server_dialog(authed_page)


def test_an_expired_session_on_the_servers_page_goes_to_sign_in(authed_page: Page, app_url: str) -> None:
    authed_page.route("**/api/servers", lambda route: _fulfill_json(route, {"error": "Authentication required"}, 401))

    with authed_page.expect_request("**/login**"):
        authed_page.goto(f"{app_url}/servers")


def test_an_expired_session_in_the_worker_groups_panel_goes_to_sign_in(authed_page: Page, app_url: str) -> None:
    authed_page.route(
        "**/api/worker-groups", lambda route: _fulfill_json(route, {"error": "Authentication required"}, 401)
    )

    with authed_page.expect_request("**/login**"):
        authed_page.goto(f"{app_url}/settings")


class TestServersAPIIntegration:
    """Verify the /api/servers REST endpoints back the page's JS calls."""

    def test_servers_list_endpoint_returns_a_list(self, app_url: str, auth_token: str):
        # Use requests (not page.request) to avoid the Playwright Python↔Node
        # IPC stall under parallel load. Same pattern as the canary fix.
        response = requests.get(
            f"{app_url}/api/servers",
            headers={"X-Auth-Token": auth_token},
            timeout=30,
        )
        assert response.status_code == 200
        data = response.json()
        # Endpoint shape: ``{"servers": [...]}`` (auth redacted).
        assert isinstance(data, dict)
        assert isinstance(data.get("servers"), list)

    def test_health_check_endpoint_404s_for_unknown_server(self, app_url: str, auth_token: str):
        """The unified health-check endpoint replaces the old per-vendor
        ``/jellyfin/fix-trickplay`` route. Confirm it's wired up by hitting
        a known-bad id and asserting the 404."""
        response = requests.get(
            f"{app_url}/api/servers/does-not-exist/health-check",
            headers={"X-Auth-Token": auth_token},
            timeout=30,
        )
        assert response.status_code == 404
