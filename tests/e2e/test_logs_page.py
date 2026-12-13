"""E2E tests for /logs page (load + basic UI)."""

from __future__ import annotations

import pytest
from playwright.sync_api import Page, expect

from ._mocks import _fulfill_json


@pytest.fixture(scope="session", autouse=True)
def _complete_setup(complete_setup) -> None:
    return complete_setup


@pytest.mark.e2e
class TestLogsPage:
    def test_logs_page_loads(self, authed_page: Page, app_url: str) -> None:
        # Stub the streaming + history endpoints so the page renders.
        authed_page.route(
            "**/api/logs**",
            lambda r: _fulfill_json(r, {"logs": [], "files": []}),
        )
        authed_page.goto(f"{app_url}/logs")
        expect(authed_page.locator("h1.page-title")).to_have_text("Logs")
        expect(authed_page.locator("#logSearch")).to_be_visible()
        expect(authed_page.locator("#logClearBtn")).to_be_visible()
