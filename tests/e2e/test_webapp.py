"""Signing in through the login form reaches the app. The other browser tests inject the session cookie instead."""

import pytest
from playwright.sync_api import Page, expect


@pytest.mark.e2e
class TestAuthentication:
    def test_signing_in_with_the_token_opens_protected_pages(self, page: Page, app_url: str, auth_token: str):
        page.goto(f"{app_url}/login")
        page.locator("#token").fill(auth_token)
        page.locator('button[type="submit"]').click()
        page.wait_for_url(lambda url: "/login" not in url, timeout=10000)

        response = page.goto(f"{app_url}/settings")

        assert response is not None and response.status == 200
        assert page.url.endswith("/settings"), f"Expected /settings after login; got {page.url!r}"
        expect(page.locator('a[href="#section-processing"]').first).to_be_visible()
