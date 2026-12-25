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

from ._helpers import drive_wizard_to
from ._mocks import (
    _fulfill_json,
    mock_plex_libraries,
    mock_servers_list,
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
