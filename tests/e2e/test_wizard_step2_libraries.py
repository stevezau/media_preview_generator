"""E2E tests for wizard step 2: library multi-select.

Covers the regression that prompted this whole testing effort:

* Clicking a library card actually ticks the checkbox (previous bug:
  `<label for>` double-toggle left it unchecked).
* The card highlights via the .selected class.
* The Next button is enabled iff at least one card is selected.
* Empty + error states render the right copy.
"""

from __future__ import annotations

import pytest
from playwright.sync_api import Page, Route, expect

from ._helpers import drive_wizard_to, expect_wizard_step, settle, wait_until
from ._mocks import (
    _fulfill_json,
    capture_settings_save,
    mock_plex_libraries,
    mock_servers_list,
    mock_setup_state,
    mock_wizard,
)


@pytest.mark.e2e
class TestLibraryPicker:
    def test_three_library_cards_render(self, wizard_page: Page, app_url_wizard: str) -> None:
        mock_wizard(wizard_page)  # default: 3 libraries
        drive_wizard_to(wizard_page, app_url_wizard, 2)
        cards = wizard_page.locator(".library-card")
        expect(cards).to_have_count(3)

    def test_clicking_card_ticks_checkbox_and_enables_next(self, wizard_page: Page, app_url_wizard: str) -> None:
        """**The library checkbox regression test.** Click a card → the
        underlying checkbox is :checked, .selected class is on the card,
        #step2Next is enabled. (Old bug: double-toggle left it unchecked.)"""
        mock_wizard(wizard_page)
        drive_wizard_to(wizard_page, app_url_wizard, 2)

        first_card = wizard_page.locator(".library-card").first
        first_checkbox = first_card.locator('input[type="checkbox"]')
        # Pre-condition: nothing selected, Next disabled.
        expect(first_checkbox).not_to_be_checked()
        expect(wizard_page.locator("#step2Next")).to_be_disabled()

        first_card.click()
        expect(first_checkbox).to_be_checked()
        expect(first_card).to_have_class("library-card mb-0 selected")
        expect(wizard_page.locator("#step2Next")).to_be_enabled()

    def test_clicking_card_again_unticks(self, wizard_page: Page, app_url_wizard: str) -> None:
        mock_wizard(wizard_page)
        drive_wizard_to(wizard_page, app_url_wizard, 2)

        card = wizard_page.locator(".library-card").first
        cb = card.locator('input[type="checkbox"]')
        card.click()
        expect(cb).to_be_checked()
        card.click()
        expect(cb).not_to_be_checked()
        expect(wizard_page.locator("#step2Next")).to_be_disabled()

    def test_zero_libraries_renders_empty_grid(self, wizard_page: Page, app_url_wizard: str) -> None:
        mock_wizard(wizard_page, libs=[])
        drive_wizard_to(wizard_page, app_url_wizard, 1)
        with wizard_page.expect_response("**/api/plex/libraries**"):
            wizard_page.locator("#step1Next").click()
        # The spinner goes once the answer is drawn; without that wait an unloaded and a failed list look empty too.
        expect(wizard_page.locator("#libraryLoading")).to_be_hidden()
        expect(wizard_page.locator("#libraryGrid .alert-danger")).to_have_count(0)
        expect(wizard_page.locator(".library-card")).to_have_count(0)
        expect(wizard_page.locator("#libraryGrid")).to_contain_text("Plex returned no movie, TV or photo libraries")
        expect(wizard_page.locator("#step2Next")).to_be_disabled()

    def test_a_failed_library_list_says_why_and_keeps_next_disabled(
        self, wizard_page: Page, app_url_wizard: str
    ) -> None:
        mock_wizard(wizard_page)
        drive_wizard_to(wizard_page, app_url_wizard, 1)
        # Step 1's connection test reads the same endpoint, so the failure starts after it.
        mock_plex_libraries(wizard_page, status=502)
        wizard_page.locator("#step1Next").click()

        error = wizard_page.locator("#libraryGrid .alert-danger")
        expect(error).to_contain_text("Couldn't load libraries: Unauthorized")
        expect(error).to_contain_text("Try changing the Server URL above.")
        expect(wizard_page.locator("#step2Next")).to_be_disabled()

    def test_a_photo_library_is_offered_and_starts_unticked(self, wizard_page: Page, app_url_wizard: str) -> None:
        mock_wizard(
            wizard_page,
            libs=[
                {"id": "1", "name": "Films", "type": "movie", "display_type": "movie"},
                {"id": "2", "name": "Phone", "type": "photo", "display_type": "photo"},
            ],
        )
        drive_wizard_to(wizard_page, app_url_wizard, 2)

        card = wizard_page.locator(".library-card").filter(has_text="Phone")
        expect(card).to_contain_text("Photos")
        expect(card.locator('input[type="checkbox"]')).not_to_be_checked()

    @pytest.mark.parametrize("refresh_status", [200, 502])
    def test_next_saves_the_picks_then_reads_their_details_from_plex(
        self, wizard_page: Page, app_url_wizard: str, refresh_status: int
    ) -> None:
        """The picks go with their name and type. A failed refresh must not keep someone on this step."""
        calls: list[str] = []
        picks: list[dict] = []
        mock_wizard(wizard_page)
        servers = [{"id": "emby-1", "type": "emby"}, {"id": "plex-1", "type": "plex"}]

        def on_settings(route: Route) -> None:
            if "selected_libraries" in (body := route.request.post_data_json or {}):
                calls.append("save")
                picks.extend(body["selected_libraries"])
            _fulfill_json(route, {"success": True})

        def on_refresh(route: Route) -> None:
            calls.append(route.request.url.split("/api")[1])
            _fulfill_json(route, {}, status=refresh_status)

        mock_servers_list(wizard_page, servers=servers)
        wizard_page.route("**/api/settings", on_settings)
        wizard_page.route("**/refresh-libraries", on_refresh)
        drive_wizard_to(wizard_page, app_url_wizard, 2)

        wizard_page.locator(".library-card").first.click()
        wizard_page.locator("#step2Next").click()

        expect(wizard_page.locator('div.setup-step[data-step="3"]')).to_have_class("setup-step active")
        assert calls == ["save", "/servers/plex-1/refresh-libraries"]
        assert [set(pick) for pick in picks] == [{"id", "name", "type"}]
        assert all(picks[0].values())

    def test_a_server_connected_by_hand_is_saved_under_its_own_name(
        self, wizard_page: Page, app_url_wizard: str
    ) -> None:
        mocks = mock_wizard(wizard_page)
        drive_wizard_to(wizard_page, app_url_wizard, 3)

        (saved,) = [body for body in mocks.settings_saved if "plex_url" in body]
        assert saved["plex_name"] == "Attic Plex"


@pytest.mark.e2e
class TestSignInWithPlex:
    def test_the_signed_in_token_lists_the_servers_and_is_saved(self, wizard_page: Page, app_url_wizard: str) -> None:
        """Without the token in the save, the Plex server is stored with none and nothing can sign in to it."""
        server_tokens: list[str | None] = []
        posts: list[dict] = []
        pin = {"id": 1, "code": "x", "auth_url": "about:blank", "authenticated": True, "auth_token": "signed-in"}
        server = {"name": "Loft", "machine_id": "bbb", "host": "192.168.1.11", "port": 32400, "ssl": False,
                  "local": True, "uri": "http://192.168.1.11:32400", "owned": True}  # fmt: skip

        def servers(route: Route) -> None:
            server_tokens.append(route.request.headers.get("x-plex-token"))
            _fulfill_json(route, {"servers": [server]})

        def settings(route: Route) -> None:
            if route.request.method != "POST":
                route.continue_()
                return
            posts.append(route.request.post_data_json)
            _fulfill_json(route, {"success": True})

        wizard_page.route("**/api/plex/auth/pin**", lambda route: _fulfill_json(route, pin))
        wizard_page.route("**/api/plex/servers", servers)
        wizard_page.route("**/api/settings", settings)
        mock_plex_libraries(wizard_page)

        wizard_page.goto(app_url_wizard + "/setup")
        wizard_page.locator('.wizard-vendor-btn[data-vendor="plex"]').click()
        wizard_page.locator("#plexSignInBtn").click()
        expect(wizard_page.locator("#step1Next")).to_be_enabled(timeout=10000)
        wizard_page.locator("#step1Next").click()
        wizard_page.locator("#serverSelect").select_option(index=1)
        wizard_page.locator(".library-card").first.click()
        wizard_page.locator("#step2Next").click()

        expect(wizard_page.locator('div.setup-step[data-step="3"]')).to_have_class("setup-step active")
        assert server_tokens[0] == "signed-in"
        assert posts[0]["plex_token"] == "signed-in"

    def test_a_reload_before_the_server_is_saved_keeps_the_sign_in(
        self, wizard_page: Page, app_url_wizard: str
    ) -> None:
        """The app saves the token only with the server, so the browser tab has to keep it across a reload."""
        server_tokens: list[str | None] = []
        mock_wizard(wizard_page)
        _sign_in_with_two_servers(wizard_page, app_url_wizard)

        def servers(route: Route) -> None:
            server_tokens.append(route.request.headers.get("x-plex-token"))
            route.fallback()

        wizard_page.route("**/api/plex/servers", servers)
        mock_setup_state(wizard_page, current_step=2, state={"chosenVendor": "plex"})
        wizard_page.reload()

        expect(wizard_page.locator("#serverSelect")).to_be_visible()
        assert server_tokens == ["signed-in-token"]


def _sign_in_with_two_servers(page: Page, app_url: str, first_name: str | None = "Attic") -> None:
    """Sign in on step 1 against a mocked plex.tv that approves at once and lists two servers, then open step 2.

    ``first_name`` is None for a server that nobody has named.
    """
    servers = [
        {
            "name": name,
            "machine_id": machine_id,
            "host": host,
            "port": 32400,
            "ssl": False,
            "local": True,
            "uri": f"http://{host}:32400",
            "owned": True,
        }
        for name, machine_id, host in ((first_name, "aaa", "attic.lan"), ("Loft", "bbb", "loft.lan"))
    ]
    page.route(
        "**/api/plex/auth/pin**",
        lambda route: _fulfill_json(
            route,
            {"id": 1, "code": "x", "auth_url": "about:blank", "authenticated": True, "auth_token": "signed-in-token"},
        ),
    )
    page.route("**/api/plex/servers", lambda route: _fulfill_json(route, {"servers": servers}))
    page.goto(f"{app_url}/setup")
    page.evaluate("() => { window.open = () => ({closed: false, location: {}, close() {}}); }")
    page.locator('.wizard-vendor-btn[data-vendor="plex"]').click()
    page.locator("#plexSignInBtn").click()
    expect(page.locator("#step1Next")).to_be_enabled(timeout=10000)
    page.locator("#step1Next").click()
    expect(page.locator("#serverSelect")).to_be_visible()


@pytest.mark.e2e
class TestPickingTheServerOnStep2:
    def test_another_server_clears_the_picks_and_next_saves_what_is_on_screen(
        self, wizard_page: Page, app_url_wizard: str
    ) -> None:
        mock_wizard(wizard_page)
        saved = capture_settings_save(wizard_page)
        _sign_in_with_two_servers(wizard_page, app_url_wizard)
        select = wizard_page.locator("#serverSelect")
        card = wizard_page.locator(".library-card").first

        select.select_option(index=1)
        expect(wizard_page.locator("#serverUrlInput")).to_have_value("http://attic.lan:32400")
        card.click()
        select.select_option(index=2)
        expect(wizard_page.locator("#serverUrlInput")).to_have_value("http://loft.lan:32400")
        expect(card.locator("input")).not_to_be_checked()
        assert saved == []
        card.click()
        wizard_page.locator("#step2Next").click()

        expect_wizard_step(wizard_page, 3)
        assert saved[0] == {
            "plex_url": "http://loft.lan:32400",
            "plex_name": "Loft",
            "plex_verify_ssl": True,
            "plex_token": "signed-in-token",
            "selected_libraries": [{"id": "1", "name": "Movies", "type": "movie"}],
        }

    def test_a_server_without_a_name_is_listed_by_its_address_and_saved_without_one(
        self, wizard_page: Page, app_url_wizard: str
    ) -> None:
        mock_wizard(wizard_page)
        saved = capture_settings_save(wizard_page)
        _sign_in_with_two_servers(wizard_page, app_url_wizard, first_name=None)
        select = wizard_page.locator("#serverSelect")

        expect(select.locator("option").nth(1)).to_have_text("Unnamed Plex (attic.lan:32400) (owned)")
        select.select_option(index=1)
        wizard_page.locator(".library-card").first.click()
        wizard_page.locator("#step2Next").click()

        expect_wizard_step(wizard_page, 3)
        assert (saved[0]["plex_url"], saved[0]["plex_name"]) == ("http://attic.lan:32400", None)

    def test_a_late_library_list_for_the_server_picked_before_is_dropped(
        self, wizard_page: Page, app_url_wizard: str
    ) -> None:
        mock_wizard(wizard_page)
        asked: list[Route] = []
        wizard_page.route("**/api/plex/libraries", lambda route: asked.append(route))
        _sign_in_with_two_servers(wizard_page, app_url_wizard)

        wizard_page.locator("#serverSelect").select_option(index=1)
        wait_until(wizard_page, lambda: len(asked) == 1)
        wizard_page.locator("#serverSelect").select_option(index=2)
        wait_until(wizard_page, lambda: len(asked) == 2)
        _fulfill_json(asked[1], {"libraries": [{"id": "1", "name": "New", "type": "movie"}]})
        expect(wizard_page.locator(".library-card")).to_contain_text("New")
        with wizard_page.expect_response("**/api/plex/libraries"):
            _fulfill_json(asked[0], {"libraries": [{"id": "1", "name": "Old", "type": "movie"}]})
        settle(wizard_page)

        expect(wizard_page.locator(".library-card")).to_have_count(1)
        expect(wizard_page.locator(".library-card")).to_contain_text("New")

    def test_a_refused_save_keeps_step_2_and_the_certificate_choice(
        self, wizard_page: Page, app_url_wizard: str
    ) -> None:
        mock_wizard(wizard_page)
        saved: list[dict] = []

        def settings(route: Route) -> None:
            if route.request.method == "POST":
                saved.append(route.request.post_data_json)
                _fulfill_json(route, {"error": "read-only"}, status=500)
            else:
                route.fallback()

        wizard_page.route("**/api/settings", settings)
        wizard_page.goto(f"{app_url_wizard}/setup")
        wizard_page.locator('.wizard-vendor-btn[data-vendor="plex"]').click()
        wizard_page.evaluate("document.getElementById('manualConnectDetails').open = true")
        wizard_page.locator("#manualPlexUrl").fill("https://plex.local:32400")
        wizard_page.locator("#manualPlexToken").fill("tok")
        wizard_page.locator("#manualPlexVerifySsl").uncheck()
        wizard_page.locator("#manualPlexTestBtn").click()
        wizard_page.locator("#step1Next").click()
        expect(wizard_page.locator("#setupPlexVerifySsl")).not_to_be_checked()
        wizard_page.locator(".library-card").first.click()
        assert saved == []

        wizard_page.locator("#step2Next").click()

        expect(wizard_page.locator(".toast").filter(has_text="Couldn't save the server and libraries")).to_be_visible()
        expect_wizard_step(wizard_page, 2)
        expect(wizard_page.locator("#step2Next")).to_be_enabled()
        assert saved[0]["plex_verify_ssl"] is False


@pytest.mark.e2e
def test_connecting_by_hand_clears_the_failed_server_list_message(wizard_page: Page, app_url_wizard: str) -> None:
    mock_wizard(wizard_page)
    pin = {"id": 1, "code": "x", "auth_url": "about:blank", "authenticated": True, "auth_token": "signed-in"}
    wizard_page.route("**/api/plex/auth/pin**", lambda route: _fulfill_json(route, pin))
    wizard_page.route("**/api/plex/servers", lambda route: _fulfill_json(route, {"error": "plex.tv is down"}, 502))
    wizard_page.goto(app_url_wizard + "/setup")
    wizard_page.evaluate("() => { window.open = () => ({closed: false, location: {}, close() {}}); }")
    wizard_page.locator('.wizard-vendor-btn[data-vendor="plex"]').click()
    wizard_page.locator("#plexSignInBtn").click()
    wizard_page.locator("#step1Next").click()
    expect(wizard_page.locator("#serverLoadError")).to_be_visible()

    wizard_page.locator("#step2Back").click()
    wizard_page.evaluate("document.getElementById('manualConnectDetails').open = true")
    wizard_page.locator("#manualPlexUrl").fill("http://plex.local:32400")
    wizard_page.locator("#manualPlexToken").fill("tok")
    wizard_page.locator("#manualPlexTestBtn").click()
    expect(wizard_page.locator("#manualPlexResult")).to_contain_text("Connected")
    wizard_page.locator("#step1Next").click()

    expect_wizard_step(wizard_page, 2)
    expect(wizard_page.locator(".library-card").first).to_be_visible()
    expect(wizard_page.locator("#serverLoadError")).to_be_hidden()
