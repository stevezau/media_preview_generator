"""Page layouts at desktop and phone width: the Logs, Webhook activity, Automation, setup and login pages."""

import pytest
from playwright.sync_api import expect

from ._helpers import _activity, _logs, _resume
from ._mocks import save_evidence

pytestmark = pytest.mark.e2e
# A theme only changes colours, so each width runs once, in one theme each.
SIZES = [(1440, "light"), (390, "dark")]


@pytest.mark.parametrize("width,theme", SIZES)
def test_operational_pages_fit_viewport(authed_page, app_url, width, theme):
    page = authed_page
    page.set_viewport_size({"width": width, "height": 900 if width > 400 else 844})
    page.add_init_script(f"localStorage.setItem('theme', '{theme}')")
    _logs(page)
    _activity(page)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    for route in ["logs", "webhook-activity", "automation"]:
        page.goto(app_url + "/" + route)
        expect(page.locator("h1")).to_be_visible()
        if route == "logs":
            expect(page.locator(".log-line")).to_have_count(2)
        if route == "webhook-activity":
            expect(page.locator("#historyFilterCount")).to_contain_text("2 of 2")
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1"), route
        if (width == 390 and theme == "dark" and route in ["logs", "webhook-activity"]) or (
            width == 1440 and theme == "light" and route == "automation"
        ):
            save_evidence(page, f"operations-{route}-{width}-{theme}.png")
    assert not errors


@pytest.mark.parametrize("width,theme", SIZES)
def test_setup_and_login_fit_viewport(wizard_page, app_url_wizard, width, theme):
    page = wizard_page
    page.set_viewport_size({"width": width, "height": 900 if width > 400 else 844})
    page.add_init_script(f"localStorage.setItem('theme', '{theme}')")
    _resume(page, "jellyfin")
    page.goto(app_url_wizard + "/setup")
    expect(page.locator("#step3Next")).to_be_enabled()
    expect(page.locator("#setupProgressCurrent")).to_have_text("Step 2 of 4 · Paths")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")
    page.locator("#setupPathPreviewHeading").scroll_into_view_if_needed()
    if width == 390 and theme == "dark":
        save_evidence(page, "operations-setup-390-dark.png")
    page.context.clear_cookies()
    page.goto(app_url_wizard + "/login")
    expect(page.locator("#token")).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")
    if width == 1440:
        save_evidence(page, "operations-login-1440.png")
