"""E2E tests for /automation (webhooks/triggers) page."""

from __future__ import annotations

import pytest
from playwright.sync_api import Page, Route, expect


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
class TestWebhookSettingsLoadFailure:
    def test_nothing_is_saved_until_the_settings_load(self, authed_page: Page, app_url: str) -> None:
        posted: list[dict] = []
        app_is_up = [False]

        def settings(route: Route) -> None:
            if route.request.method == "POST":
                posted.append(route.request.post_data_json)
                route.fulfill(json={"success": True})
            elif app_is_up[0]:
                route.fulfill(json={"webhook_enabled": True, "webhook_delay": 120})
            else:
                route.fulfill(status=500, json={"error": "The app is restarting"})

        authed_page.route("**/api/settings", settings)
        authed_page.goto(f"{app_url}/automation")

        error = authed_page.locator("#settingsLoadError")
        expect(error).to_contain_text("The app is restarting")
        switch = authed_page.locator("#webhookEnabled")
        expect(switch).to_be_disabled()
        expect(authed_page.locator("#webhookDelay")).to_be_disabled()
        # Even a change the page hears about saves nothing: the form still shows its defaults.
        switch.dispatch_event("change")

        app_is_up[0] = True
        authed_page.locator("#settingsLoadRetry").click()

        expect(error).to_be_hidden()
        expect(authed_page.locator("#webhookDelay")).to_have_value("120")
        # A field that loses focus unchanged saves nothing, so the first post is the change below.
        switch.focus()
        authed_page.locator("#webhookDelay").focus()
        switch.blur()
        with authed_page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/api/settings")):
            switch.click()
        assert posted == [{"webhook_enabled": False}]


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
