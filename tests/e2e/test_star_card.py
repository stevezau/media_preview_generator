"""E2E: the Dashboard's star card. Any answer removes it, and it stays gone."""

from __future__ import annotations

from collections.abc import Generator

import pytest
from playwright.sync_api import BrowserContext, Page, expect
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from media_preview_generator.web.jobs import JobManager

from ._mocks import _fulfill_json
from .conftest import _capture_session_cookie, _seed_settings_complete, e2e_app

REPO = "https://github.com/stevezau/media_preview_generator"


@pytest.fixture
def star_app(tmp_path) -> Generator[str, None, None]:
    """An app of its own per test: answering the card is for good."""
    config_dir = str(tmp_path / "config")
    _seed_settings_complete(config_dir)
    manager = JobManager(config_dir=config_dir)
    job = manager.create_job(library_name="Movies")
    manager.set_job_outcome(job.id, {"generated": 12345})
    manager.complete_job(job.id)
    manager.close()
    with e2e_app(config_dir) as url:
        yield url


@pytest.mark.e2e
@pytest.mark.parametrize(
    "answer", ["card link", "card link, middle click", "top bar link", "top bar link, middle click", "Dismiss"]
)
def test_any_answer_removes_the_card_for_good(page: Page, context: BrowserContext, star_app: str, answer: str) -> None:
    context.add_cookies([_capture_session_cookie(star_app)])
    # The new tab the Star link opens stays off the network.
    context.route(f"{REPO}**", lambda route: route.fulfill(body="GitHub", content_type="text/html"))
    page.route("**/api/system/whats-new", lambda route: _fulfill_json(route, {"has_new": False, "entries": []}))
    page.goto(f"{star_app}/")
    card = page.locator("#starCard")
    expect(card).to_contain_text("12,000+ new previews made")
    control = {
        "card link": card.get_by_role("link", name="Star on GitHub"),
        "top bar link": page.locator("#navStarBtn"),
        "Dismiss": card.get_by_role("button", name="Dismiss"),
    }[answer.partition(",")[0]]

    with page.expect_response("**/api/system/star-card/answered") as answered:
        if "middle" in answer:
            # Playwright can hang on the background tab a middle click opens, so only the answer is checked.
            control.click(button="middle")
        elif answer == "Dismiss":
            control.click()
        else:
            with context.expect_page() as new_tab:
                control.click()
            expect(new_tab.value).to_have_url(REPO)

    assert answered.value.ok
    expect(card).to_be_hidden()
    page.reload()
    expect(page.locator(".dashboard-summary-row")).to_be_visible()
    expect(card).to_have_count(0)


@pytest.mark.e2e
def test_top_bar_star_keeps_you_on_the_page_when_your_session_has_expired(
    page: Page, context: BrowserContext, star_app: str
) -> None:
    context.add_cookies([_capture_session_cookie(star_app)])
    context.route(f"{REPO}**", lambda route: route.fulfill(body="GitHub", content_type="text/html"))
    page.goto(f"{star_app}/settings")
    page.route("**/api/system/star-card/answered", lambda route: route.fulfill(status=401, json={"error": "no"}))

    with page.expect_console_message(lambda m: "Could not save the star card answer" in m.text):
        with context.expect_page():
            page.locator("#navStarBtn").click()

    # The sign-in page would load a moment after the warning.
    with pytest.raises(PlaywrightTimeoutError):
        page.wait_for_url(lambda url: "/settings" not in url, timeout=2000)
