"""E2E tests for /logs page (load + basic UI)."""

from __future__ import annotations

import re

import pytest
from playwright.sync_api import Page, expect

from ._mocks import _fulfill_json


@pytest.mark.e2e
class TestLogsPage:
    def test_logs_page_loads(self, authed_page: Page, app_url: str) -> None:
        # An empty history; live lines arrive over SocketIO.
        authed_page.route(
            "**/api/logs/history**",
            lambda r: _fulfill_json(r, {"lines": [], "has_more": False, "oldest_ts": ""}),
        )
        authed_page.goto(f"{app_url}/logs")
        expect(authed_page.locator("h1.page-title")).to_have_text("Logs")
        expect(authed_page.locator("#logSearch")).to_be_visible()
        expect(authed_page.locator("#logClearBtn")).to_be_visible()

    def test_a_choice_of_level_is_kept_when_the_settings_cannot_be_read(self, authed_page: Page, app_url: str) -> None:
        authed_page.add_init_script(
            "localStorage.setItem('logViewerLevel', 'DEBUG'); localStorage.setItem('logViewerLevel_server', 'DEBUG');"
        )
        authed_page.route("**/api/settings", lambda r: r.fulfill(status=500, json={"error": "locked"}))
        authed_page.route("**/api/logs/history**", lambda r: _fulfill_json(r, {"lines": [], "has_more": False}))
        authed_page.goto(f"{app_url}/logs")

        expect(authed_page.locator("#serverLevelBadge")).to_contain_text("unknown")
        expect(authed_page.locator('.log-level-btn[data-level="DEBUG"]')).to_be_enabled()
        expect(authed_page.locator('.log-level-btn[data-level="DEBUG"]')).to_have_class(re.compile(r"\b(on|active)\b"))
        assert authed_page.evaluate("localStorage.getItem('logViewerLevel_server')") == "DEBUG"

    def test_load_older_stays_when_an_answer_has_no_lines_but_more_follow(
        self, authed_page: Page, app_url: str
    ) -> None:
        def history(route) -> None:
            older = "before=" in route.request.url
            lines = [] if older else [{"ts": "2026-10-04 10:00:00.000", "msg": "Newest", "level": "INFO"}]
            _fulfill_json(route, {"lines": lines, "has_more": True, "oldest_ts": "2026-10-04 10:00:00.000"})

        authed_page.route("**/api/logs/history**", history)
        authed_page.goto(f"{app_url}/logs")
        with authed_page.expect_response(lambda r: "before=" in r.url):
            authed_page.locator("#loadOlderBtn").click()

        expect(authed_page.locator("#loadOlderBtn")).to_be_enabled()
        expect(authed_page.locator("#loadOlderBtn")).to_be_visible()

    def test_copy_does_not_say_copied_when_the_browser_refused(self, authed_page: Page, app_url: str) -> None:
        authed_page.route(
            "**/api/logs/history**",
            lambda r: _fulfill_json(
                r, {"lines": [{"ts": "2026-10-04 10:00:00.000", "msg": "A line", "level": "INFO"}], "has_more": False}
            ),
        )
        authed_page.goto(f"{app_url}/logs")
        expect(authed_page.locator(".log-line")).to_have_count(1)
        authed_page.evaluate(
            "Object.defineProperty(navigator, 'clipboard', {value: undefined}); document.execCommand = () => false;"
        )
        authed_page.locator("#logCopyBtn").click()

        expect(authed_page.locator("#toastBody")).to_contain_text("Select the text and copy it yourself.")
        expect(authed_page.locator("#logCopyBtn")).to_have_attribute("title", "Copy visible logs to clipboard")
