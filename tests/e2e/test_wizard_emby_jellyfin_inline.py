"""E2E tests for the Emby/Jellyfin inline connection panel in step 1.

After the popup-vs-inline fix, picking Emby or Jellyfin reveals the
shared connection form INSIDE step 1's card (no Bootstrap modal).
After save, `mediaServerAdded` event jumps the wizard to step 3.
"""

from __future__ import annotations

import pytest
from playwright.sync_api import Page, expect

from ._helpers import expect_wizard_step
from ._mocks import (
    capture_servers_save,
    mock_emby_password_auth,
    mock_jellyfin_quick_connect,
    mock_servers_test_connection,
    mock_wizard,
)


@pytest.mark.e2e
class TestEmbyInline:
    def test_emby_password_save_advances_to_step3(self, wizard_page: Page, app_url_wizard: str) -> None:
        mock_wizard(wizard_page)
        mock_emby_password_auth(wizard_page, ok=True)
        mock_servers_test_connection(wizard_page, ok=True, server_name="Test Emby")
        captured = capture_servers_save(wizard_page, vendor="emby")

        wizard_page.goto(f"{app_url_wizard}/setup")
        wizard_page.wait_for_load_state("domcontentloaded")
        wizard_page.locator('.wizard-vendor-btn[data-vendor="emby"]').click()
        # Inline form visible, no modal popup.
        expect(wizard_page.locator("#ejConnectPanel")).to_be_visible()
        assert wizard_page.locator("#addServerModal").count() == 0

        # Fill connection details.
        wizard_page.locator("#serverUrl").fill("http://emby.local:8096")
        wizard_page.locator("#serverName").fill("Test Emby")
        # Default auth method is password — fields are visible.
        wizard_page.locator("#authUsername").fill("admin")
        wizard_page.locator("#authPassword").fill("hunter2")
        wizard_page.locator("#step-connect-test").click()

        # Connection test result panel renders.
        expect(wizard_page.locator("#connectResult")).to_contain_text("Connected")
        wizard_page.locator("#step-result-save").click()

        # Wizard advances to step 3 (path mappings + exclude paths).
        # Pre-3.8 the mediaServerAdded handler skipped E/J users to step 4;
        # vendor-parity work routes them through step 3 so they can set
        # path mappings on the just-added server's record. The Plex
        # config-folder block is hidden via #step3PlexConfigSection for E/J.
        expect(wizard_page.locator('div.setup-step[data-step="3"]')).to_have_class("setup-step active")
        expect(wizard_page.locator("#step3PlexConfigSection")).to_be_hidden()
        assert captured == [
            {
                "type": "emby",
                "name": "Test Emby",
                "url": "http://emby.local:8096",
                "auth": {"method": "password", "access_token": "emby-tok", "user_id": "emby-user-1"},
                "verify_ssl": True,
            }
        ]

    def test_saving_the_same_address_again_after_back_updates_the_server(
        self, wizard_page: Page, app_url_wizard: str
    ) -> None:
        mock_wizard(wizard_page)
        mock_emby_password_auth(wizard_page, ok=True)
        mock_servers_test_connection(wizard_page, ok=True, server_name="Test Emby")
        created = capture_servers_save(wizard_page, vendor="emby")
        updated: list[dict] = []

        def list_saved(route) -> None:
            if route.request.method != "GET":
                route.fallback()
                return
            route.fulfill(json={"servers": [{"id": "srv-test-1", **body} for body in created]})

        def record_put(route) -> None:
            if route.request.method == "PUT":
                updated.append(route.request.post_data_json)
            route.fallback()

        wizard_page.route("**/api/servers", list_saved)
        wizard_page.route("**/api/servers/srv-test-1", record_put)
        wizard_page.goto(f"{app_url_wizard}/setup")
        wizard_page.wait_for_load_state("domcontentloaded")

        def add(url: str, name: str) -> None:
            wizard_page.locator('.wizard-vendor-btn[data-vendor="emby"]').click()
            wizard_page.locator("#serverUrl").fill(url)
            wizard_page.locator("#serverName").fill(name)
            wizard_page.locator("#authUsername").fill("admin")
            wizard_page.locator("#authPassword").fill("hunter2")
            wizard_page.locator("#step-connect-test").click()
            expect(wizard_page.locator("#connectResult")).to_contain_text("Connected")
            wizard_page.locator("#step-result-save").click()
            expect(wizard_page.locator('div.setup-step[data-step="3"]')).to_have_class("setup-step active")

        add("http://emby.local:8096", "Test Emby")
        wizard_page.locator("#step3Back").click()
        add("http://EMBY.local:8096/", "Renamed Emby")

        assert [body["name"] for body in created] == ["Test Emby"]
        assert [body["name"] for body in updated] == ["Renamed Emby"]


@pytest.mark.e2e
def test_back_from_step_3_keeps_the_added_server_and_next_returns(wizard_page: Page, app_url_wizard: str) -> None:
    mock_wizard(wizard_page)
    mock_emby_password_auth(wizard_page, ok=True)
    mock_servers_test_connection(wizard_page, ok=True, server_name="Test Emby")
    captured = capture_servers_save(wizard_page, vendor="emby")
    wizard_page.goto(f"{app_url_wizard}/setup")
    wizard_page.locator('.wizard-vendor-btn[data-vendor="emby"]').click()
    wizard_page.locator("#serverUrl").fill("http://emby.local:8096")
    wizard_page.locator("#serverName").fill("Test Emby")
    wizard_page.locator("#authUsername").fill("admin")
    wizard_page.locator("#authPassword").fill("hunter2")
    wizard_page.locator("#step-connect-test").click()
    expect(wizard_page.locator("#connectResult")).to_contain_text("Connected")
    wizard_page.locator("#step-result-save").click()
    expect_wizard_step(wizard_page, 3)

    wizard_page.locator("#step3Back").click()
    expect(wizard_page.locator("#addedServerNote")).to_contain_text("is added")
    expect(wizard_page.locator("#vendorPicker")).to_be_visible()
    wizard_page.locator("#step1Next").click()

    expect_wizard_step(wizard_page, 3)
    assert len(captured) == 1
    # Picking a different server type starts that type's step 1 over.
    wizard_page.locator("#step3Back").click()
    wizard_page.locator('.wizard-vendor-btn[data-vendor="plex"]').click()
    expect(wizard_page.locator("#step1Next")).to_be_disabled()


@pytest.mark.e2e
class TestJellyfinInline:
    def test_jellyfin_quick_connect_save_advances_to_step3(self, wizard_page: Page, app_url_wizard: str) -> None:
        mock_wizard(wizard_page)
        polls = mock_jellyfin_quick_connect(wizard_page, code="ABC123", poll_attempts_until_authenticated=2)
        mock_servers_test_connection(wizard_page, ok=True, server_name="Test Jellyfin")
        captured = capture_servers_save(wizard_page, vendor="jellyfin")

        wizard_page.goto(f"{app_url_wizard}/setup")
        wizard_page.wait_for_load_state("domcontentloaded")
        wizard_page.locator('.wizard-vendor-btn[data-vendor="jellyfin"]').click()
        expect(wizard_page.locator("#ejConnectPanel")).to_be_visible()

        wizard_page.locator("#serverUrl").fill("http://jellyfin.local:8096")
        wizard_page.locator("#serverName").fill("Test Jellyfin")
        # Switch to Quick Connect auth method.
        wizard_page.locator("#auth-quick").check()
        card = wizard_page.locator("#quickConnectCode")
        wizard_page.locator("#quickConnectStart").click()
        # The displayed code matches the mock.
        expect(card).to_contain_text("ABC123")
        expect(card).to_contain_text("Waiting for approval")
        # The page polls every 2 s and keeps waiting through the first answer; the second says approved.
        expect(card).to_contain_text("Approved", timeout=8000)
        assert polls == [False, True]
        wizard_page.locator("#step-connect-test").click()
        expect(wizard_page.locator("#connectResult")).to_contain_text("Connected")
        wizard_page.locator("#step-result-save").click()

        # Same rationale as the Emby test above — E/J flows visit step 3
        # for vendor-neutral path mappings before continuing to step 4.
        expect(wizard_page.locator('div.setup-step[data-step="3"]')).to_have_class("setup-step active")
        expect(wizard_page.locator("#step3PlexConfigSection")).to_be_hidden()
        assert captured == [
            {
                "type": "jellyfin",
                "name": "Test Jellyfin",
                "url": "http://jellyfin.local:8096",
                "auth": {"method": "quick_connect", "access_token": "jf-qc-tok", "user_id": "jf-qc-user"},
                "verify_ssl": True,
            }
        ]


def _fill_emby_login(page: Page, app_url: str) -> None:
    page.goto(f"{app_url}/setup")
    page.locator('.wizard-vendor-btn[data-vendor="emby"]').click()
    page.locator("#serverUrl").fill("http://emby.local:8096")
    page.locator("#authUsername").fill("admin")
    page.locator("#authPassword").fill("hunter2")


@pytest.mark.e2e
class TestConnectionTestInSetup:
    def test_a_failed_test_stays_on_the_form_and_test_again_succeeds(
        self, wizard_page: Page, app_url_wizard: str
    ) -> None:
        mock_wizard(wizard_page)
        mock_emby_password_auth(wizard_page)
        mock_servers_test_connection(wizard_page, ok=False, message="Connection refused at the URL")
        created = capture_servers_save(wizard_page, vendor="emby")
        _fill_emby_login(wizard_page, app_url_wizard)

        wizard_page.locator("#step-connect-test").click()

        expect(wizard_page.locator("#connectFormError")).to_contain_text("Connection refused at the URL")
        expect(wizard_page.locator("#step-connect-test")).to_contain_text("Test again")
        # Setup needs a server that answers.
        expect(wizard_page.locator("#step-connect-save")).to_have_count(0)
        assert created == []

        mock_servers_test_connection(wizard_page, server_name="Loft Emby")
        wizard_page.locator("#step-connect-test").click()

        expect(wizard_page.locator("#connectResult")).to_contain_text("Connected to Loft Emby")
        expect(wizard_page.locator("#connectFormError")).to_be_hidden()

    def test_an_empty_display_name_saves_the_servers_own_name(self, wizard_page: Page, app_url_wizard: str) -> None:
        mock_wizard(wizard_page)
        mock_emby_password_auth(wizard_page)
        mock_servers_test_connection(wizard_page, server_name="Loft Emby")
        created = capture_servers_save(wizard_page, vendor="emby")
        _fill_emby_login(wizard_page, app_url_wizard)
        wizard_page.locator("#step-connect-test").click()
        save = wizard_page.locator("#step-result-save")
        expect(save).to_have_text("Save and continue")

        save.click()

        expect_wizard_step(wizard_page, 3)
        assert [body["name"] for body in created] == ["Loft Emby"]
