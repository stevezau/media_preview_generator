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


@pytest.mark.e2e
@pytest.mark.parametrize("shared_backend_app", [{"webhook_delay": 600}], indirect=True)
class TestWebhookDelayTheSliderCannotShow:
    def test_switching_webhooks_off_does_not_post_the_delay(
        self, shared_backend_page: Page, shared_backend_app: tuple[str, str]
    ) -> None:
        url, _config_dir = shared_backend_app
        page = shared_backend_page
        page.goto(f"{url}/automation")
        switch = page.locator("#webhookEnabled")
        expect(switch).to_be_enabled()
        expect(page.locator("#delayValue")).to_have_text("600")

        with page.expect_request(
            lambda request: request.method == "POST" and request.url.endswith("/api/settings")
        ) as posted:
            switch.uncheck()

        assert posted.value.post_data_json == {"webhook_enabled": False}
