"""E2E tests for /automation (webhooks/triggers) page."""

from __future__ import annotations

import pytest
from playwright.sync_api import Page, expect


@pytest.mark.e2e
class TestAutomationCopy:
    def test_overview_intro_is_concise(self, authed_page: Page, app_url: str) -> None:
        authed_page.goto(f"{app_url}/automation")
        authed_page.wait_for_load_state("domcontentloaded")
        # New trimmed copy.
        expect(authed_page.locator("#section-webhooks-overview")).to_contain_text(
            "Webhooks start jobs automatically when new media lands"
        )


@pytest.mark.e2e
class TestAutomationSections:
    def test_decision_list_sends_each_way_of_adding_media_to_its_setup(self, authed_page: Page, app_url: str) -> None:
        authed_page.goto(f"{app_url}/automation")
        authed_page.wait_for_load_state("domcontentloaded")
        rows = authed_page.locator(".decision-row")
        expect(rows.first).to_be_visible()
        links = rows.evaluate_all("els => els.map(e => [e.id, e.querySelector('a[href]').getAttribute('href')])")
        assert links == [
            ["trigger-arr", "#section-webhooks-sonarr-radarr"],
            ["trigger-custom", "#section-webhooks-custom"],
            ["trigger-plex", "/servers"],
            ["trigger-emby", "/servers"],
            ["trigger-jellyfin", "/servers"],
        ]

    def test_back_after_the_triggers_link_returns_to_schedules(self, authed_page: Page, app_url: str) -> None:
        authed_page.goto(f"{app_url}/automation#schedules")
        authed_page.wait_for_load_state("domcontentloaded")
        schedules = authed_page.locator("#pane-schedules")
        expect(schedules).to_be_visible()

        authed_page.locator("#section-schedules-overview a[href='#section-webhooks-sonarr-radarr']").click()
        expect(authed_page.locator("#pane-triggers")).to_be_visible()
        expect(authed_page).to_have_url(f"{app_url}/automation#section-webhooks-sonarr-radarr")

        authed_page.go_back()
        expect(schedules).to_be_visible()
        expect(authed_page.locator("#pane-triggers")).to_be_hidden()
