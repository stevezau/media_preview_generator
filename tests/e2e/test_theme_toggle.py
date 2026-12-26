"""E2E tests for the theme toggle (light/dark + localStorage persistence)."""

from __future__ import annotations

import pytest
from playwright.sync_api import Page, expect

from ._mocks import mock_dashboard_defaults

pytestmark = pytest.mark.e2e


def _theme(page: Page) -> str:
    return page.evaluate("document.documentElement.getAttribute('data-bs-theme')")


def test_the_toggle_flips_the_theme_and_the_choice_survives_a_reload(authed_page: Page, app_url: str) -> None:
    mock_dashboard_defaults(authed_page)
    authed_page.goto(f"{app_url}/")
    html = authed_page.locator("html")
    initial = _theme(authed_page)
    chosen = "light" if initial == "dark" else "dark"

    authed_page.locator("#themeToggleBtn").click()

    expect(html).to_have_attribute("data-bs-theme", chosen)
    assert authed_page.evaluate("localStorage.getItem('theme')") == chosen
    authed_page.reload()
    expect(html).to_have_attribute("data-bs-theme", chosen)


def test_the_wizard_toggle_is_the_same_switch(wizard_page: Page, app_url_wizard: str) -> None:
    authed_page = wizard_page
    authed_page.goto(f"{app_url_wizard}/setup")
    button = authed_page.locator("#setupThemeBtn")
    dark = _theme(authed_page) == "dark"
    chosen = "light" if dark else "dark"

    button.click()

    expect(authed_page.locator("html")).to_have_attribute("data-bs-theme", chosen)
    expect(button).to_have_attribute("title", f"Switch to {'dark' if chosen == 'light' else 'light'} theme")
    expect(button).to_have_attribute("aria-pressed", "true" if chosen == "dark" else "false")
    assert authed_page.evaluate("localStorage.getItem('theme')") == chosen
