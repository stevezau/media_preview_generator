"""E2E tests for /automation (webhooks/triggers) page."""

from __future__ import annotations

import pytest
from playwright.sync_api import Page, Route, expect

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
class TestWebhookSecretGenerate:
    @staticmethod
    def _open(page: Page, app_url: str, stored: str) -> list[dict]:
        posted: list[dict] = []

        def settings(route: Route) -> None:
            if route.request.method == "POST":
                posted.append(route.request.post_data_json)
                route.fulfill(json={"success": True})
            else:
                route.fulfill(json={"webhook_enabled": True, "webhook_delay": 60, "webhook_secret": stored})

        page.route("**/api/settings", settings)
        page.goto(f"{app_url}/automation")
        expect(page.locator("#webhookSecretGenerate")).to_be_enabled()
        return posted

    def test_generate_saves_the_new_secret(self, authed_page: Page, app_url: str) -> None:
        posted = self._open(authed_page, app_url, stored="")

        with authed_page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/api/settings")):
            authed_page.locator("#webhookSecretGenerate").click()

        secret = authed_page.locator("#webhookSecret").input_value()
        assert len(secret) == 32
        assert posted == [{"webhook_secret": secret}]

    def test_generate_asks_before_replacing_a_stored_secret(self, authed_page: Page, app_url: str) -> None:
        posted = self._open(authed_page, app_url, stored="****")

        authed_page.locator("#webhookSecretGenerate").click()
        expect(authed_page.locator("#appConfirmModal")).to_contain_text("Replace the webhook secret")
        assert posted == []
        with authed_page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/api/settings")):
            accept_app_confirm(authed_page)

        assert posted == [{"webhook_secret": authed_page.locator("#webhookSecret").input_value()}]


@pytest.mark.e2e
def test_a_refused_copy_leaves_the_copy_button_as_it_was(authed_page: Page, app_url: str) -> None:
    # Both ways of copying refuse: the clipboard API and the older copy command.
    authed_page.add_init_script(
        "Object.defineProperty(navigator, 'clipboard',"
        " {value: {writeText: () => Promise.reject(new Error('refused'))}});"
        " document.execCommand = () => false;"
    )
    authed_page.goto(f"{app_url}/automation#section-webhooks-custom")
    button = authed_page.get_by_role("button", name="Copy custom webhook URL")
    # The class comes off again after a moment, so every change of it is recorded as it happens.
    button.evaluate(
        "b => { window.copiedSeen = false;"
        " new MutationObserver(() => { window.copiedSeen ||= b.classList.contains('copied'); })"
        ".observe(b, {attributeFilter: ['class']}); }"
    )

    button.click()

    expect(authed_page.locator(".toast").filter(has_text="Select the URL and copy it yourself.")).to_be_visible()
    assert authed_page.evaluate("window.copiedSeen") is False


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
