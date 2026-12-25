"""Slow queue reads must render, while changed selections still reject stale answers."""

from __future__ import annotations

from urllib.parse import parse_qs, urlparse

import pytest
from playwright.sync_api import Page, Route, expect

from ._helpers import _SOCKET_STUB, _emit, _job, settle, wait_until
from ._mocks import _fulfill_json, mock_dashboard_defaults

pytestmark = pytest.mark.e2e


def _open_with_held_queue(page: Page, app_url: str, *, fake_clock: bool) -> tuple[Page, list[Route]]:
    mock_dashboard_defaults(page)
    page.add_init_script(_SOCKET_STUB)
    if fake_clock:
        # Installed before the page loads so its timers (the five-second poll) can be fast-forwarded.
        page.clock.install()
    held: list[Route] = []
    page.route("**/api/jobs?**", lambda route: held.append(route))
    page.goto(f"{app_url}/")
    wait_until(page, lambda: len(held) >= 1)
    return page, held


@pytest.fixture
def held_queue(authed_page: Page, app_url: str) -> tuple[Page, list[Route]]:
    return _open_with_held_queue(authed_page, app_url, fake_clock=False)


@pytest.fixture
def held_queue_fast_clock(authed_page: Page, app_url: str) -> tuple[Page, list[Route]]:
    return _open_with_held_queue(authed_page, app_url, fake_clock=True)


def _answer(route: Route, name: str, *, page: int = 1) -> None:
    _fulfill_json(route, {"jobs": [_job(name)], "total": 100, "pages": 2, "page": page})


def test_slow_first_queue_read_survives_poll_and_socket_refreshes(held_queue_fast_clock) -> None:
    page, held = held_queue_fast_clock
    # Reproduce a response slower than the real five-second dashboard poll.
    page.clock.fast_forward(5200)
    _emit(page, "connect", {})
    _emit(page, "job_created", _job("new-job"))
    _emit(page, "job_paused", {"id": "new-job"})
    settle(page)
    assert len(held) == 1, "Same-selection refreshes must share the in-flight read"

    _answer(held[0], "slow-first-result")
    expect(page.locator("#job-row-slow-first-result")).to_be_visible()
    # A subsequent refresh can read changes made while the first read was busy.
    _emit(page, "connect", {})
    wait_until(page, lambda: len(held) >= 2)
    assert len(held) == 2
    _answer(held[1], "after-events")
    expect(page.locator("#job-row-after-events")).to_be_visible()
    expect(page.locator("#job-row-slow-first-result")).to_have_count(0)


@pytest.mark.parametrize("selection", ["filter", "page", "forced-refresh"])
def test_new_selection_wins_over_late_old_queue_response(held_queue, selection: str) -> None:
    page, held = held_queue
    if selection == "filter":
        page.locator("#jobStatusFilter").select_option("failed")
    elif selection == "page":
        page.evaluate("() => { jobTotalPages = 2; goToJobPage(2); }")
    else:
        page.evaluate("() => { loadJobs({force: true}); }")
    wait_until(page, lambda: len(held) >= 2)
    query = parse_qs(urlparse(held[1].request.url).query)
    expected = {"page": ["2" if selection == "page" else "1"], "per_page": ["50"], "status": ["active"]}
    if selection == "filter":
        expected["status"] = ["failed"]
    assert query == expected
    _answer(held[1], "current-selection", page=2 if selection == "page" else 1)
    expect(page.locator("#job-row-current-selection")).to_be_visible()
    _answer(held[0], "stale-selection")
    settle(page)
    expect(page.locator("#job-row-current-selection")).to_be_visible()
    expect(page.locator("#job-row-stale-selection")).to_have_count(0)


def test_failed_queue_read_releases_refresh_for_retry(held_queue) -> None:
    page, held = held_queue
    _fulfill_json(held[0], {"error": "Temporarily unavailable"}, status=503)
    expect(page.locator("#jobQueue")).to_contain_text("Couldn't load the job queue. Try again.")
    _emit(page, "connect", {})
    wait_until(page, lambda: len(held) >= 2)
    _answer(held[1], "recovered")
    expect(page.locator("#job-row-recovered")).to_be_visible()


def test_failed_refresh_after_a_good_read_keeps_the_rows_on_screen(held_queue) -> None:
    page, held = held_queue
    _answer(held[0], "already-shown")
    expect(page.locator("#job-row-already-shown")).to_be_visible()
    _emit(page, "connect", {})
    wait_until(page, lambda: len(held) >= 2)
    # The row is on screen before the page has seen the failure, so wait for the page to report it.
    with page.expect_console_message(lambda message: "Failed to load jobs" in message.text):
        _fulfill_json(held[1], {"error": "Temporarily unavailable"}, status=503)
    expect(page.locator("#job-row-already-shown")).to_be_visible()
    expect(page.locator("#jobQueue")).not_to_contain_text("Couldn't load the job queue")


def test_old_response_does_not_release_a_newer_read_still_in_flight(held_queue) -> None:
    page, held = held_queue
    page.locator("#jobStatusFilter").select_option("failed")
    wait_until(page, lambda: len(held) >= 2)
    _answer(held[0], "stale-selection")
    settle(page)
    _emit(page, "connect", {})
    settle(page)
    assert len(held) == 2, "Completing an old selection must not clear the newer in-flight read"
    expect(page.locator("#job-row-stale-selection")).to_have_count(0)
    _answer(held[1], "current-selection")
    expect(page.locator("#job-row-current-selection")).to_be_visible()
