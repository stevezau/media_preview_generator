"""E2E tests for /logs page: load, the level and history requests, the live tail and the line cap."""

from __future__ import annotations

import re
from urllib.parse import quote_plus

import pytest
from playwright.sync_api import Page, Route, expect

from ._helpers import _logs, wait_until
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

    def test_a_choice_of_level_is_kept_when_the_settings_cannot_be_read(self, authed_page: Page, app_url: str) -> None:
        authed_page.add_init_script(
            "localStorage.setItem('logViewerLevel', 'DEBUG'); localStorage.setItem('logViewerLevel_server', 'DEBUG');"
        )
        authed_page.route("**/api/settings", lambda r: r.fulfill(status=500, json={"error": "locked"}))
        authed_page.route("**/api/logs/history**", lambda r: _fulfill_json(r, {"lines": [], "has_more": False}))
        authed_page.goto(f"{app_url}/logs")

        expect(authed_page.locator("#serverLevelBadge")).to_contain_text("unknown")
        expect(authed_page.locator('.log-level-btn[data-level="DEBUG"]')).to_be_enabled()
        expect(authed_page.locator('.log-level-btn[data-level="DEBUG"]')).to_have_class(re.compile(r"\b(on|active)\b"))
        assert authed_page.evaluate("localStorage.getItem('logViewerLevel_server')") == "DEBUG"

    def test_load_older_stays_when_an_answer_has_no_lines_but_more_follow(
        self, authed_page: Page, app_url: str
    ) -> None:
        def history(route) -> None:
            older = "before=" in route.request.url
            lines = [] if older else [{"ts": "2026-10-04 10:00:00.000", "msg": "Newest", "level": "INFO"}]
            _fulfill_json(route, {"lines": lines, "has_more": True, "oldest_ts": "2026-10-04 10:00:00.000"})

        authed_page.route("**/api/logs/history**", history)
        authed_page.goto(f"{app_url}/logs")
        with authed_page.expect_response(lambda r: "before=" in r.url):
            authed_page.locator("#loadOlderBtn").click()

        expect(authed_page.locator("#loadOlderBtn")).to_be_enabled()
        expect(authed_page.locator("#loadOlderBtn")).to_be_visible()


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
    wait_until(page, lambda: len(pending) >= 2, 10_000)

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
    wait_until(page, lambda: len(pending) >= 1, 10_000)
    # Lines that arrive while the first history is loading wait for it.
    _fire(page, "connect")
    _fire(page, "log_message", _line(2))
    _fire(page, "log_message", _line(3))
    _fulfill_json(pending[0], {"lines": [_line(1), _line(2)], "has_more": False})
    wait_until(page, lambda: len(pending) >= 2, 10_000)
    _fulfill_json(pending[1], {"lines": [_line(1), _line(2), _line(3)], "has_more": False})
    expect(page.locator(".log-line .log-msg")).to_have_text(["line 1", "line 2", "line 3"])

    _fire(page, "disconnect")
    _fire(page, "connect")
    wait_until(page, lambda: len(pending) >= 3, 10_000)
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


@pytest.mark.e2e
def test_logs_raw_structured_group_filter_and_download_keep_facts(authed_page, app_url):
    _logs(authed_page)
    authed_page.goto(app_url + "/logs")
    expect(authed_page.locator(".log-line")).to_have_count(2)
    authed_page.locator("#logViewBtn").click()
    authed_page.locator("#logGroupSource").check()
    expect(authed_page.locator(".log-source-heading")).to_have_count(2)
    authed_page.locator("#logSource").select_option("publisher")
    expect(authed_page.locator("#logCount")).to_have_text("1 of 2 lines")
    authed_page.locator(".log-line:not(.log-line-hidden)").click()
    authed_page.locator("#logViewBtn").click()
    authed_page.locator("#logView").select_option("raw")
    expect(authed_page.locator(".log-line:not(.log-line-hidden) .log-detail")).to_be_hidden()
    expect(authed_page.locator(".log-line:not(.log-line-hidden) .log-raw")).to_contain_text("publisher.publish:17")
    with authed_page.expect_download() as download_info:
        authed_page.locator("#logDownloadBtn").click()
    content = download_info.value.path().read_text()
    assert "publisher.publish:17" in content and "2026-10-04 10:01:00.000" in content
    assert "Permission denied <script>alert(1)</script>" in content
    assert "Processing" not in content
    authed_page.locator("#logSearchRegex").click()
    authed_page.locator("#logSearch").fill("[")
    expect(authed_page.locator("#logFeedback")).to_contain_text("invalid")


@pytest.mark.e2e
def test_older_logs_failure_remains_visible_after_filtering(authed_page, app_url):
    _logs(authed_page)

    def history(route):
        if "before=" in route.request.url:
            _fulfill_json(route, {"error": "offline"}, status=503)
        else:
            _fulfill_json(
                route,
                {
                    "lines": [{"ts": "2026-10-04 10:00:00.000", "msg": "Existing message"}],
                    "has_more": True,
                    "oldest_ts": "2026-10-04 10:00:00.000",
                },
            )

    authed_page.route("**/api/logs/history**", history)
    authed_page.goto(app_url + "/logs")
    authed_page.locator("#loadOlderBtn").click()
    expect(authed_page.locator("#logFeedback")).to_contain_text("Couldn't load older messages")
    authed_page.locator("#logSearch").fill("Existing")
    expect(authed_page.locator("#logFeedback")).to_contain_text("Couldn't load older messages")
    expect(authed_page.locator("#loadOlderBtn")).to_be_enabled()


@pytest.mark.e2e
def test_an_empty_older_page_says_there_is_nothing_older(authed_page, app_url):
    _logs(authed_page)

    def history(route):
        if "before=" in route.request.url:
            _fulfill_json(route, {"lines": [], "has_more": False})
        else:
            line = {"ts": "2026-10-04 10:00:00.000", "msg": "Existing message"}
            _fulfill_json(route, {"lines": [line], "has_more": True, "oldest_ts": line["ts"]})

    authed_page.route("**/api/logs/history**", history)
    authed_page.goto(app_url + "/logs")
    expect(authed_page.locator("#logOldestNote")).to_be_hidden()
    authed_page.locator("#loadOlderBtn").click()
    expect(authed_page.locator("#loadOlderBtn")).to_be_hidden()
    expect(authed_page.locator("#logOldestNote")).to_be_visible()
