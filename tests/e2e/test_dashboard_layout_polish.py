"""The summary cards line up, a job count filters the job list, and the logs button sits on the activity line."""

from __future__ import annotations

from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import Page, expect

from ._helpers import _SOCKET_STUB, _job
from ._mocks import _fulfill_json, mock_dashboard_defaults

pytestmark = pytest.mark.e2e


def test_the_system_card_is_as_tall_as_quick_actions_and_job_statistics_together(
    authed_page: Page, app_url: str
) -> None:
    page = authed_page
    mock_dashboard_defaults(page)
    page.add_init_script(_SOCKET_STUB)
    page.set_viewport_size({"width": 1600, "height": 900})
    page.goto(f"{app_url}/")

    for card in (".dashboard-system-card", ".dashboard-quick-card", ".dashboard-stats-card"):
        expect(page.locator(card)).to_be_visible()
    page.wait_for_load_state("networkidle")  # the system and quick cards fill in from API reads
    system, quick, stats = (
        page.locator(sel).bounding_box()
        for sel in (".dashboard-system-card", ".dashboard-quick-card", ".dashboard-stats-card")
    )
    assert abs(system["y"] - quick["y"]) <= 1, (system, quick)
    assert abs((system["y"] + system["height"]) - (stats["y"] + stats["height"])) <= 1, (system, stats)
    assert quick["y"] + quick["height"] < stats["y"], (quick, stats)


@pytest.mark.parametrize(
    ("tile", "status"),
    [
        ("statPending", "pending"),
        ("statRunning", "running"),
        ("statCompleted", "completed"),
        ("statFailed", "failed"),
        ("statCancelled", "cancelled"),
        ("statTotal", None),
    ],
)
def test_a_job_count_opens_the_job_list_on_those_jobs(
    authed_page: Page, app_url: str, tile: str, status: str | None
) -> None:
    page = authed_page
    mock_dashboard_defaults(page)
    page.add_init_script(_SOCKET_STUB)
    page.goto(f"{app_url}/")
    page.wait_for_load_state("networkidle")

    with page.expect_request(lambda r: "/api/jobs?" in r.url) as asked:
        page.locator(f".dash-stat:has(#{tile})").click()

    assert parse_qs(urlsplit(asked.value.url).query).get("status", [None])[0] == status
    expect(page.locator(f"#jobStatusTabs button[data-status='{status or ''}']")).to_have_attribute(
        "aria-pressed", "true"
    )


def test_only_a_count_of_zero_is_quiet_and_cancelled_jobs_are_not_an_alarm(authed_page: Page, app_url: str) -> None:
    page = authed_page
    mock_dashboard_defaults(page)
    page.add_init_script(_SOCKET_STUB)
    stats = {"total": 5, "pending": 0, "running": 0, "completed": 2, "failed": 0, "cancelled": 3}
    page.route("**/api/jobs/stats", lambda r: _fulfill_json(r, stats))
    page.goto(f"{app_url}/")

    expect(page.locator("#statTotal")).to_have_text("5")
    quiet = page.locator(".dash-stat.is-zero .dash-stat-value").evaluate_all("els => els.map(e => e.id)")
    assert quiet == ["statPending", "statRunning", "statFailed"]
    segments = page.locator("#jobOutcomeBar i").evaluate_all(
        "els => els.map(e => [e.title, e.className, getComputedStyle(e).backgroundColor !== 'rgba(0, 0, 0, 0)'])"
    )
    assert segments == [["2 completed", "ok", True], ["3 cancelled", "off", True]]


@pytest.mark.parametrize("width", [1400, 1300, 1250, 1101, 1100, 900, 768, 390, 360, 320])
def test_every_job_count_label_fits_inside_its_tile(authed_page: Page, app_url: str, width: int) -> None:
    page = authed_page
    mock_dashboard_defaults(page)
    page.add_init_script(_SOCKET_STUB)
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(f"{app_url}/")
    expect(page.locator(".dash-stat")).to_have_count(6)
    # The app uses the system font, and some are wider than the one here.
    page.add_style_tag(content=".dash-stat-label { letter-spacing: 0.08em; }")

    spare = page.locator(".dash-stat").evaluate_all(
        """els => els.map(e => {
            const label = document.createRange();
            label.selectNodeContents(e.querySelector('.dash-stat-label'));
            return [label.toString().trim(), e.getBoundingClientRect().right - label.getBoundingClientRect().right];
        })"""
    )
    assert all(room >= 4 for _, room in spare), spare


@pytest.mark.parametrize(
    ("enabled", "summary", "warns"),
    [
        ([True, True], "2 schedules, all enabled", False),
        ([True, False], "2 schedules, 1 disabled", False),
        ([False, False], "2 schedules, all disabled", True),
    ],
)
def test_the_schedule_summary_warns_only_when_every_schedule_is_off(
    authed_page: Page, app_url: str, enabled: list[bool], summary: str, warns: bool
) -> None:
    page = authed_page
    mock_dashboard_defaults(page)
    page.add_init_script(_SOCKET_STUB)
    rows = [
        {"id": f"s{i}", "name": f"Schedule {i}", "enabled": on, "next_run": None, "config": {}}
        for i, on in enumerate(enabled)
    ]
    page.route("**/api/schedules", lambda r: _fulfill_json(r, {"schedules": rows, "load_status": {"status": "ok"}}))
    page.goto(f"{app_url}/")

    foot = page.locator(".dash-sched-foot")
    expect(foot).to_have_text(summary)
    assert ("is-warn" in (foot.get_attribute("class") or "").split()) is warns


def test_with_no_schedules_the_card_keeps_its_words_whole_on_a_small_phone(authed_page: Page, app_url: str) -> None:
    page = authed_page
    mock_dashboard_defaults(page)
    page.add_init_script(_SOCKET_STUB)
    page.set_viewport_size({"width": 360, "height": 900})
    page.goto(f"{app_url}/")
    name = page.locator("#scheduleTeaserBody .dash-sched-name")
    expect(name).to_have_text("No schedules")
    page.add_style_tag(content=".dash-sched-name { letter-spacing: 0.08em; }")
    lines = name.evaluate(
        "e => Math.round(e.getBoundingClientRect().height / parseFloat(getComputedStyle(e).lineHeight))"
    )
    assert lines == 1


def test_open_logs_button_sits_on_the_activity_line_not_beside_the_paths(authed_page: Page, app_url: str) -> None:
    page = authed_page
    mock_dashboard_defaults(page)
    page.add_init_script(_SOCKET_STUB)
    job = _job("run-1", status="running")
    page.route("**/api/jobs?**", lambda r: _fulfill_json(r, {"jobs": [job], "total": 1, "pages": 1, "page": 1}))
    page.set_viewport_size({"width": 1600, "height": 900})
    page.goto(f"{app_url}/")

    page.locator("#job-row-run-1 .job-details-toggle, #job-row-run-1 .exp").first.click()
    activity = page.locator("#job-detail-run-1 .job-current-activity")
    button = activity.locator(".job-detail-actions")
    expect(button).to_contain_text("Open logs and files")
    a = activity.bounding_box()
    b = button.bounding_box()
    assert a and b
    assert a["y"] <= b["y"] and b["y"] + b["height"] <= a["y"] + a["height"] + 1
    assert abs((b["x"] + b["width"]) - (a["x"] + a["width"])) < 8
