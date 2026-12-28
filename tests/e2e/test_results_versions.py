"""E2E: the "This update improves results" bell card and the Settings lines for older results.

The first group drives the real page scripts against mocked endpoints. The last test runs the real backend: a
pending Previews offer shows in the bell, Redo starts a real job, and the card goes away.
"""

from __future__ import annotations

import json

import pytest
from playwright.sync_api import Page, expect

from ._backend import api
from ._mocks import _fulfill_json, mock_dashboard_defaults, mock_worker_groups

_INTRO_LINE = "12 files read by an earlier version of Intro & Credits may get better results."
_PREVIEWS_LINE = "Previews made before 7 Dec 2026 use an earlier version."


def _card(*, previews: bool = True, intro: bool = True) -> dict:
    sections = []
    if intro:
        sections.append(
            {
                "text": f"Intro & Credits: finds credits that start earlier. {_INTRO_LINE}",
                "buttons": [
                    {
                        "label": "Redo them",
                        "post": "/api/results-versions/intro_credits/redo",
                        "done": {"title": "Job started", "text": "Redo older Intro & Credits is on the Dashboard."},
                        "failed": "start the redo",
                    },
                    {"label": "Keep", "post": "/api/results-versions/intro_credits/keep", "failed": "keep the results"},
                ],
            }
        )
    if previews:
        sections.append(
            {
                "text": _PREVIEWS_LINE,
                "buttons": [
                    {
                        "label": "Redo them",
                        "post": "/api/results-versions/previews/redo",
                        "done": {"title": "Job started", "text": "Redo older previews is on the Dashboard."},
                        "failed": "start the redo",
                    },
                    {"label": "Keep", "post": "/api/results-versions/previews/keep", "failed": "keep the results"},
                ],
            }
        )
    if not sections:
        return {"notifications": []}
    return {
        "notifications": [
            {
                "id": "results_versions",
                "title": "This update improves results",
                "severity": "info",
                "body_html": "",
                "sections": sections,
                "dismissable": True,
                "permanent_dismissable": False,
                "dismiss_title": "Same as Keep for every feature in this card",
                "dismissed_text": "Older results are kept.",
            }
        ]
    }


class _Card:
    """Mocked bell card: the notification list shrinks as sections are redone or kept."""

    def __init__(self, page: Page) -> None:
        self.page = page
        self.posts: list[tuple[str, str]] = []
        self.dismissed = False
        self.remaining = {"intro_credits": True, "previews": True}
        self.list_requests = 0
        mock_dashboard_defaults(page)
        mock_worker_groups(page)
        page.route("**/api/system/notifications", self._list)
        page.route("**/api/results-versions/*/*", self._action)
        page.route("**/api/system/notifications/results_versions/dismiss", self._dismiss)

    def _list(self, route) -> None:
        self.list_requests += 1
        body = _card(previews=self.remaining["previews"], intro=self.remaining["intro_credits"])
        _fulfill_json(route, body)

    def _action(self, route) -> None:
        feature, action = route.request.url.rsplit("/", 2)[-2:]
        self.posts.append((route.request.method, f"/api/results-versions/{feature}/{action}"))
        self.remaining[feature] = False
        _fulfill_json(
            route, {"job_ids": ["j1"]} if action == "redo" else {"ok": True}, 202 if action == "redo" else 200
        )

    def _dismiss(self, route) -> None:
        self.dismissed = True
        self.remaining = {"intro_credits": False, "previews": False}
        _fulfill_json(route, {"ok": True})

    def open(self, app_url: str) -> None:
        self.page.goto(f"{app_url}/")
        expect(self.page.locator('.notification-entry[data-notification-id="results_versions"]')).to_have_count(
            1, timeout=8000
        )
        self.page.locator("#notificationBellBtn").click()

    def sections(self):
        return self.page.locator('.notification-entry[data-notification-id="results_versions"] .notification-section')


@pytest.mark.e2e
def test_card_renders_two_features_with_buttons(authed_page: Page, app_url: str) -> None:
    card = _Card(authed_page)
    card.open(app_url)

    sections = card.sections()
    expect(sections).to_have_count(2)
    expect(sections.nth(0)).to_contain_text(_INTRO_LINE)
    expect(sections.nth(1)).to_contain_text(_PREVIEWS_LINE)
    buttons = authed_page.locator('[data-notification-id="results_versions"] .notification-section button')
    assert buttons.all_inner_texts() == ["Redo them", "Keep", "Redo them", "Keep"]
    # Empty body: no "Show details" link.
    expect(authed_page.locator('[data-notification-id="results_versions"] .notification-toggle-details')).to_have_count(
        0
    )
    dismiss = authed_page.locator('[data-notification-id="results_versions"] .ov-nt-dismiss')
    expect(dismiss).to_have_attribute("title", "Same as Keep for every feature in this card")
    expect(authed_page.locator('[data-notification-id="results_versions"] .ov-nt-perm')).to_have_count(0)


@pytest.mark.e2e
def test_redo_posts_and_card_updates(authed_page: Page, app_url: str) -> None:
    card = _Card(authed_page)
    card.open(app_url)
    requests_before = card.list_requests

    card.sections().nth(0).get_by_role("button", name="Redo them").click()

    expect(card.sections()).to_have_count(1)
    expect(card.sections().nth(0)).to_contain_text(_PREVIEWS_LINE)
    assert card.posts == [("POST", "/api/results-versions/intro_credits/redo")]
    assert card.list_requests > requests_before
    expect(authed_page.get_by_text("Redo older Intro & Credits is on the Dashboard.")).to_be_visible()


@pytest.mark.e2e
def test_keep_posts_and_clears_that_section(authed_page: Page, app_url: str) -> None:
    card = _Card(authed_page)
    card.open(app_url)

    card.sections().nth(1).get_by_role("button", name="Keep").click()

    expect(card.sections()).to_have_count(1)
    expect(card.sections().nth(0)).to_contain_text(_INTRO_LINE)
    assert card.posts == [("POST", "/api/results-versions/previews/keep")]


@pytest.mark.e2e
def test_dismiss_posts_session_dismiss_and_card_disappears(authed_page: Page, app_url: str) -> None:
    card = _Card(authed_page)
    card.open(app_url)

    authed_page.locator('[data-notification-id="results_versions"] .ov-nt-dismiss').click()

    expect(authed_page.locator('.notification-entry[data-notification-id="results_versions"]')).to_have_count(0)
    assert card.dismissed
    assert card.posts == []


@pytest.mark.e2e
def test_non_api_post_target_is_ignored(authed_page: Page, app_url: str) -> None:
    mock_dashboard_defaults(authed_page)
    mock_worker_groups(authed_page)
    evil_requests: list[str] = []
    authed_page.route("**://evil.example/**", lambda route: (evil_requests.append(route.request.url), route.abort()))
    body = _card(previews=False)
    body["notifications"][0]["sections"][0]["buttons"] = [
        {"label": "Redo them", "post": "//evil.example/x"},
        {"label": "Keep", "post": "/api/results-versions/intro_credits/keep"},
    ]
    authed_page.route("**/api/system/notifications", lambda route: _fulfill_json(route, body))
    authed_page.goto(f"{app_url}/")

    section = authed_page.locator('[data-notification-id="results_versions"] .notification-section')
    expect(section).to_have_count(1, timeout=8000)
    assert section.locator("button").all_inner_texts() == ["Keep"]
    assert evil_requests == []


def _versions_body(*, show_intro: bool) -> dict:
    def row(key: str, label: str, show: bool, line: str) -> dict:
        return {
            "key": key,
            "label": label,
            "count": 12 if key == "intro_credits" else None,
            "since": "2026-12-07T00:00:00+00:00",
            "line": line if show else "",
            "offer": "pending" if show else "keep",
            "show": show,
            "enabled": True,
        }

    return {
        "features": [
            row("previews", "Previews", False, ""),
            row("chapter_thumbnails", "Chapter thumbnails", False, ""),
            row("intro_credits", "Intro & Credits", show_intro, _INTRO_LINE),
            row("loudness", "Loudness analysis", False, ""),
            row("voice", "Voice activity", False, ""),
        ]
    }


@pytest.mark.e2e
def test_settings_line_appears_and_redo_hides_it(authed_page: Page, app_url: str) -> None:
    mock_dashboard_defaults(authed_page)
    state = {"show": True}
    posts: list[str] = []

    def versions(route) -> None:
        _fulfill_json(route, _versions_body(show_intro=state["show"]))

    def redo(route) -> None:
        posts.append(route.request.url)
        state["show"] = False
        _fulfill_json(route, {"job_ids": ["j1"]}, 202)

    authed_page.route("**/api/results-versions", versions)
    authed_page.route("**/api/results-versions/intro_credits/redo", redo)
    authed_page.goto(f"{app_url}/settings")

    line = authed_page.locator('.results-version-line[data-feature="intro_credits"]')
    expect(line).to_be_visible(timeout=8000)
    expect(line).to_contain_text(_INTRO_LINE)
    for hidden in ("previews", "chapter_thumbnails", "loudness", "voice"):
        expect(authed_page.locator(f'.results-version-line[data-feature="{hidden}"]')).to_be_hidden()

    authed_page.locator("#resultsRedo-intro_credits").click()

    expect(line).to_be_hidden()
    assert len(posts) == 1
    assert posts[0].endswith("/api/results-versions/intro_credits/redo")


@pytest.mark.e2e
def test_settings_lines_stay_hidden_when_nothing_is_older(authed_page: Page, app_url: str) -> None:
    mock_dashboard_defaults(authed_page)
    authed_page.route("**/api/results-versions", lambda route: _fulfill_json(route, _versions_body(show_intro=False)))
    with authed_page.expect_response("**/api/results-versions") as answered:
        authed_page.goto(f"{app_url}/settings")
    answered.value.finished()
    # The lines are filled from the answer; a task queued after it runs once that is done.
    authed_page.evaluate("new Promise(resolve => setTimeout(resolve, 0))")

    expect(authed_page.locator(".results-version-line")).to_have_count(5)
    expect(authed_page.locator(".results-version-line:not([hidden])")).to_have_count(0)


_SERVER = {
    "id": "jf1",
    "type": "jellyfin",
    "name": "Jellyfin",
    "enabled": True,
    "url": "http://127.0.0.1:9",
    "auth": {"method": "api_key", "api_key": "k"},
    "libraries": [{"id": "1", "name": "TV", "remote_paths": ["/data/TV"], "enabled": True}],
}


@pytest.mark.e2e
@pytest.mark.parametrize(
    "shared_backend_app",
    [
        {
            "media_servers": [_SERVER],
            "_schema_version": 25,
            "results_versions": {
                "previews": {"seen": [0], "since": "2026-12-07T00:00:00+00:00", "offer": None, "redone": None}
            },
        }
    ],
    indirect=True,
)
def test_real_backend_redo_starts_a_job_and_card_goes_away(shared_backend_page: Page, shared_backend_app) -> None:
    app_url, _ = shared_backend_app
    page = shared_backend_page
    entry = page.locator('.notification-entry[data-notification-id="results_versions"]')

    page.goto(f"{app_url}/")
    expect(entry).to_have_count(1, timeout=10000)
    expect(entry).to_contain_text("Previews made before")
    page.locator("#notificationBellBtn").click()

    entry.get_by_role("button", name="Redo them").click()

    expect(entry).to_have_count(0, timeout=10000)
    jobs = api("GET", app_url, "/api/jobs").json()["jobs"]
    redo_jobs = [j for j in jobs if (j.get("config") or {}).get("results_versions_redo") == "previews"]
    assert len(redo_jobs) == 1, json.dumps(jobs)[:500]
