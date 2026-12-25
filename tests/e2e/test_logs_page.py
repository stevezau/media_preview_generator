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


@pytest.mark.e2e
@pytest.mark.parametrize("has_touch", [False, True])
@pytest.mark.parametrize("width", [390, 820, 1280])
def test_the_logs_page_fits_the_window(
    browser, app_url: str, session_cookie: dict, width: int, has_touch: bool
) -> None:
    context = browser.new_context(viewport={"width": width, "height": 900}, has_touch=has_touch)
    context.add_cookies([session_cookie])
    page = context.new_page()
    try:
        page.goto(f"{app_url}/logs")
        assert page.evaluate("document.documentElement.scrollHeight") == 900
    finally:
        context.close()
