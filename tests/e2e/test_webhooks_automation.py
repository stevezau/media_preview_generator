"""E2E tests for /automation (webhooks/triggers) page."""

from __future__ import annotations

import re

import pytest
from playwright.sync_api import Page, Route, expect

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
