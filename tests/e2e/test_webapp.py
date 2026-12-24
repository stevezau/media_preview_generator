"""
E2E tests for the web application.

Tests core functionality:
- Login page
- Authentication flow
- Page navigation
"""

import pytest
from playwright.sync_api import Page, expect


@pytest.mark.e2e
class TestAuthentication:
    """Test authentication flow."""

    def test_valid_token_redirects_away_from_login(self, page: Page, app_url: str, auth_token: str):
        """Verify valid token grants access and redirects."""
        page.goto(f"{app_url}/login")

        # Fill in the token
        token_input = page.locator('input[name="token"], input[type="password"]')
        token_input.fill(auth_token)

        # Submit the form, then deterministically wait for the
        # redirect to land via wait_for_url. The redirect may go to
        # /, /setup, or /servers depending on setup-complete state —
        # use a regex that matches any non-/login destination.
        page.locator('button[type="submit"]').click()
        page.wait_for_url(lambda url: "/login" not in url, timeout=10000)
        assert "/login" not in page.url, f"Should redirect away from login, got: {page.url}"

    def test_authenticated_user_can_access_protected_pages(self, page: Page, app_url: str, auth_token: str):
        """Verify authenticated user can access the app."""
        # Login first
        page.goto(f"{app_url}/login")
        token_input = page.locator('input[name="token"], input[type="password"]')
        token_input.fill(auth_token)
        page.locator('button[type="submit"]').click()
        # Wait for the login redirect to land before navigating away.
        page.wait_for_url(lambda url: "/login" not in url, timeout=10000)

        # After login, navigate to settings.
        page.goto(f"{app_url}/settings")
        page.wait_for_load_state("domcontentloaded")
        assert page.url.endswith("/settings"), f"Expected /settings after login; got {page.url!r}"
        expect(page.locator("#section-workers")).to_be_visible()


@pytest.mark.e2e
class TestSetupWizard:
    """Test setup wizard accessibility."""

    def test_setup_page_accessible_after_login(self, page: Page, app_url: str, auth_token: str):
        """Verify setup page is accessible after authentication."""
        # Login first
        page.goto(f"{app_url}/login")
        token_input = page.locator('input[name="token"], input[type="password"]')
        token_input.fill(auth_token)
        page.locator('button[type="submit"]').click()
        page.wait_for_url(lambda url: "/login" not in url, timeout=10000)

        # Navigate to setup.
        page.goto(f"{app_url}/setup")
        page.wait_for_load_state("domcontentloaded")

        # Setup page either renders the wizard (when setup isn't
        # complete) or 302s elsewhere. Pin: the destination URL must
        # NOT be /login. A regression that 500'd or auth-bounced
        # would land back on /login and fail here.
        assert "/login" not in page.url, f"Should access setup, got: {page.url}"
