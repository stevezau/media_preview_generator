"""E2E tests for /automation (webhooks/triggers) page."""

from __future__ import annotations

import re

import pytest
from playwright.sync_api import Page, expect

from ._helpers import wait_until
from ._mocks import capture_settings_save, mock_settings_get
from .conftest import accept_app_confirm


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
class TestWebhookSecretSave:
    def test_a_typed_secret_is_saved_only_by_save_secret_after_a_confirm(self, authed_page: Page, app_url: str) -> None:
        mock_settings_get(authed_page, {"webhook_enabled": True, "webhook_delay": 60, "webhook_secret": "****"})
        saved = capture_settings_save(authed_page)
        authed_page.goto(f"{app_url}/automation")
        secret = authed_page.locator("#webhookSecret")
        expect(secret).to_be_enabled()

        secret.press_sequentially("a-new-secret-1234")
        secret.blur()
        # Past the auto-save's pause, which would have sent a half-typed secret.
        authed_page.wait_for_timeout(2000)
        assert saved == []

        authed_page.locator("#webhookSecretSave").click()
        expect(authed_page.locator("#appConfirmModalOkBtn")).to_be_visible()
        assert saved == []
        accept_app_confirm(authed_page)
        wait_until(authed_page, lambda: saved)

        assert saved == [{"webhook_secret": "a-new-secret-1234"}]


class TestWebhookSecret:
    def test_generate_saves_the_new_secret(self, authed_page: Page, app_url: str) -> None:
        mock_settings_get(authed_page, settings={"webhook_secret": ""})
        posted = capture_settings_save(authed_page)
        authed_page.goto(f"{app_url}/automation")
        generate = authed_page.locator("#webhookSecretGenerate")
        expect(generate).to_be_enabled()

        with authed_page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/api/settings")):
            generate.click()

        secret = authed_page.locator("#webhookSecret").input_value()
        assert re.fullmatch(r"[0-9a-f]{32}", secret)
        assert posted == [{"webhook_secret": secret}]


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
