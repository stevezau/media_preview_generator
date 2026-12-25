"""E2E tests for /logs page (load + basic UI)."""

from __future__ import annotations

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

    def test_a_refused_copy_does_not_report_success(self, authed_page: Page, app_url: str) -> None:
        line = {"ts": "2026-09-01 10:00:00.000", "level": "INFO", "msg": "hello", "mod": "app", "func": "f", "line": 1}
        authed_page.route(
            "**/api/logs/history**",
            lambda r: _fulfill_json(r, {"lines": [line], "has_more": False, "oldest_ts": line["ts"]}),
        )
        # Both ways of copying refuse, as a browser may over plain http.
        authed_page.add_init_script(
            "Object.defineProperty(navigator, 'clipboard', { value: undefined }); document.execCommand = () => false;"
        )
        authed_page.goto(f"{app_url}/logs")
        expect(authed_page.locator(".log-line").first).to_be_visible()

        authed_page.locator("#logCopyBtn").click()

        expect(authed_page.locator("#toastBody")).to_have_text("Use Download logs instead.")
        expect(authed_page.locator("#logCopyBtn")).to_have_attribute("title", "Copy visible logs to clipboard")
