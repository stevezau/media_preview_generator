"""E2E tests for /logs page: load, the level and history requests, the live tail and the line cap."""

from __future__ import annotations

from urllib.parse import quote_plus

import pytest
from playwright.sync_api import Page, Route, expect

from ._mocks import _fulfill_json

# A stand-in for socket.io, so a test decides when the page connects and which lines arrive live.
_FAKE_SOCKET_IO = """
window.__socks = {};
window.io = function (ns) {
    const name = typeof ns === 'string' ? ns : '/';
    const sock = {
        connected: false, handlers: {}, io: { on() {} },
        on(event, fn) { (this.handlers[event] = this.handlers[event] || []).push(fn); return this; },
        emit() {}, off() {}, connect() {}, disconnect() {},
        fire(event, data) {
            if (event === 'connect') this.connected = true;
            if (event === 'disconnect') this.connected = false;
            (this.handlers[event] || []).forEach(fn => fn(data));
        },
    };
    window.__socks[name] = sock;
    return sock;
};
"""


def _fake_socket(page: Page) -> None:
    page.add_init_script(_FAKE_SOCKET_IO)
    page.route("**/socket.io.min.js", lambda r: r.abort())


def _fire(page: Page, event: str, data: dict | None = None) -> None:
    page.evaluate("([event, data]) => window.__socks['/logs'].fire(event, data)", [event, data])


def _line(i: int, level: str = "INFO", msg: str | None = None) -> dict:
    return {
        "ts": f"2026-10-04 {10 + i // 3600:02d}:{i // 60 % 60:02d}:{i % 60:02d}.000",
        "level": level,
        "mod": "worker",
        "func": "f",
        "line": 1,
        "msg": msg or f"line {i}",
    }


def _hold_history(page: Page) -> list[Route]:
    """Leave every history request unanswered; the test answers each from the returned list."""
    pending: list[Route] = []
    # A lambda: Playwright cannot take a built-in method as a handler.
    page.route("**/api/logs/history**", lambda r: pending.append(r))
    return pending


def _wait_for_requests(page: Page, pending: list[Route], count: int) -> None:
    for _ in range(100):
        if len(pending) >= count:
            return
        page.wait_for_timeout(100)
    raise AssertionError(f"expected {count} history requests, got {len(pending)}")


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
def test_the_line_cap_keeps_the_dropped_history_loadable_and_waits_for_a_reader(
    authed_page: Page, app_url: str
) -> None:
    page = authed_page
    _fake_socket(page)
    asked: list[str] = []

    def history(route: Route) -> None:
        url = route.request.url
        asked.append(url)
        first = 0 if "before=" in url else 1000
        lines = [_line(first + i) for i in range(500)]
        _fulfill_json(route, {"lines": lines, "has_more": True, "oldest_ts": lines[0]["ts"]})

    page.route("**/api/logs/history**", history)
    page.goto(f"{app_url}/logs")
    expect(page.locator(".log-line")).to_have_count(500)
    page.evaluate(
        "lines => lines.forEach(line => window.__socks['/logs'].fire('log_message', line))",
        [_line(1500 + i) for i in range(1600)],
    )
    expect(page.locator(".log-line")).to_have_count(2000)
    expect(page.locator("#loadOlderBtn")).to_be_visible()
    page.wait_for_timeout(500)
    page.locator("#logScrollTop").click()
    page.wait_for_timeout(900)

    page.locator("#loadOlderBtn").click()

    # Asked from the oldest line still shown (line 1100), so nothing is skipped.
    expect(page.locator(".log-line")).to_have_count(2500)
    assert quote_plus(_line(1100)["ts"]) in asked[-1], asked[-1]
    # While the reader is scrolled up, a live line doesn't remove what they are reading.
    _fire(page, "log_message", _line(5000))
    expect(page.locator(".log-line")).to_have_count(2501)
    page.locator("#logScrollBottom").click()
    expect(page.locator(".log-line")).to_have_count(2000)


@pytest.mark.e2e
def test_only_the_newest_level_choice_is_drawn(authed_page: Page, app_url: str) -> None:
    page = authed_page
    _fake_socket(page)
    page.route("**/api/logs/history**", lambda r: _fulfill_json(r, {"lines": [], "has_more": False}))
    page.goto(f"{app_url}/logs")
    expect(page.locator("#logPlaceholder")).to_have_count(0)
    pending = _hold_history(page)
    page.locator(".log-level-btn[data-level=WARNING]").click()
    page.locator(".log-level-btn[data-level=ERROR]").click()
    _wait_for_requests(page, pending, 2)

    _fulfill_json(pending[1], {"lines": [_line(2, "ERROR", "error view")], "has_more": False})
    expect(page.locator(".log-line")).to_have_count(1)
    _fulfill_json(pending[0], {"lines": [_line(1, "WARNING", "warning view")], "has_more": False})
    page.wait_for_timeout(400)

    expect(page.locator(".log-line")).to_have_count(1)
    expect(page.locator("#logContainer")).to_contain_text("error view")


@pytest.mark.e2e
def test_live_lines_and_reconnects_leave_no_gap_and_no_repeat(authed_page: Page, app_url: str) -> None:
    page = authed_page
    _fake_socket(page)
    pending = _hold_history(page)
    page.goto(f"{app_url}/logs")
    _wait_for_requests(page, pending, 1)
    # Lines that arrive while the first history is loading wait for it.
    _fire(page, "connect")
    _fire(page, "log_message", _line(2))
    _fire(page, "log_message", _line(3))
    _fulfill_json(pending[0], {"lines": [_line(1), _line(2)], "has_more": False})
    _wait_for_requests(page, pending, 2)
    _fulfill_json(pending[1], {"lines": [_line(1), _line(2), _line(3)], "has_more": False})
    expect(page.locator(".log-line .log-msg")).to_have_text(["line 1", "line 2", "line 3"])

    _fire(page, "disconnect")
    _fire(page, "connect")
    _wait_for_requests(page, pending, 3)
    _fire(page, "log_message", _line(6))
    _fulfill_json(pending[2], {"lines": [_line(3), _line(4), _line(5)], "has_more": False})

    expect(page.locator(".log-line .log-msg")).to_have_text([f"line {i}" for i in range(1, 7)])


@pytest.mark.e2e
def test_the_follow_pill_says_what_the_viewer_is_doing(authed_page: Page, app_url: str) -> None:
    page = authed_page
    _fake_socket(page)
    page.route(
        "**/api/logs/history**",
        lambda r: _fulfill_json(r, {"lines": [_line(i) for i in range(200)], "has_more": False}),
    )
    page.goto(f"{app_url}/logs")
    expect(page.locator(".log-line")).to_have_count(200)
    pill = page.locator("#liveIndicator")
    _fire(page, "connect")
    expect(pill).to_have_text("Live")
    page.wait_for_timeout(500)

    page.locator("#logScrollTop").click()
    expect(pill).to_have_text("Follow paused")
    # Choosing a level and Clear both start following again.
    page.locator(".log-level-btn[data-level=WARNING]").click()
    expect(pill).to_have_text("Live")
    page.wait_for_timeout(900)
    page.locator("#logScrollTop").click()
    expect(pill).to_have_text("Follow paused")
    page.locator("#logClearBtn").click()
    expect(pill).to_have_text("Live")

    _fire(page, "disconnect")
    expect(pill).to_have_text("Reconnecting")
    page.wait_for_timeout(700)
    page.locator("#logScrollTop").click()
    expect(pill).to_have_text("Reconnecting")
    expect(pill).to_have_css("opacity", "1")
    _fire(page, "connect")
    expect(pill).to_have_text("Follow paused")
