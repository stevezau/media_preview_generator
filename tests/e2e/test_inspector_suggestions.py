"""E2E: the Adjust editor's "Suggestions (N)" popover (#490).

Candidates come from the evidence the item answer already carries. Picking one fills only that span's inputs; nothing
is sent until Save.
"""

from __future__ import annotations

import pytest
from playwright.sync_api import Page, Request, expect

from . import _inspector_fixtures as fx
from ._helpers import settle


def _open_adjust(page: Page, app_url: str, api: fx.InspectorApi) -> None:
    fx.open_file(page, app_url, fx.EPISODE)
    page.locator("#inspAdjust").click()
    expect(page.locator("#inspAdjustPanel")).to_be_visible()


def _episode_api() -> fx.InspectorApi:
    api = fx.InspectorApi()
    file, item = fx.checked_episode()
    item["evidence"].append(fx.evidence_row("introdb", "intro", 160_000, 175_000))
    api.add(file, item, fx.default_kinds(fx.EPISODE))
    return api


@pytest.mark.e2e
class TestSuggestions:
    def test_picking_a_credits_candidate_fills_the_section_and_sends_nothing(
        self, authed_page: Page, app_url: str
    ) -> None:
        api = _episode_api()
        fx.install(authed_page, api)
        writes: list[Request] = []
        authed_page.on(
            "request",
            lambda r: writes.append(r) if r.url.endswith("/api/markers/item/markers") and r.method != "GET" else None,
        )
        _open_adjust(authed_page, app_url, api)

        button = authed_page.locator("[data-suggest='credits-0'] .insp-sugg-btn")
        expect(button).to_have_text("Suggestions (3)")
        expect(authed_page.locator(".insp-sugg-pop")).to_have_count(0)
        button.click()

        pop = authed_page.locator(".insp-sugg-pop")
        expect(pop.locator(".insp-sugg-title")).to_have_text("Credits times found for this file")
        expect(pop.locator(".insp-sugg-hint")).to_have_text(
            "Pick one to put its times in Section 1. Nothing is sent until you save."
        )
        rows = pop.locator(".insp-sugg-row")
        expect(rows).to_have_count(3)
        expect(rows.nth(0).locator(".insp-sugg-source")).to_have_text("Chapters")
        expect(rows.nth(0).locator(".insp-sugg-times")).to_have_text("24:59 → end of file")
        expect(rows.nth(0).locator(".insp-sugg-status")).to_contain_text("Used for the credits start and end")
        expect(rows.nth(2).locator(".insp-sugg-source")).to_have_text("Plex's own")
        expect(rows.nth(2).locator(".insp-sugg-status")).to_contain_text("Not used")
        expect(rows.nth(2).locator(".insp-sugg-earlier")).to_have_text("From an earlier version of this file")

        rows.nth(1).click()
        expect(authed_page.locator(".insp-sugg-pop")).to_have_count(0)
        section = authed_page.locator("[data-section='1']")
        expect(section.locator(".insp-sec-head input").first).to_have_value("25:02")
        expect(authed_page.locator("[data-adjust='credits'] .insp-adjust-range")).to_have_text("25:02 → end of file")
        expect(authed_page.locator("[data-adjust='intro'] .insp-adjust-range")).to_have_text("2:45 → 2:59")
        settle(authed_page)
        assert writes == []
        assert api.saves == []

    def test_the_intro_has_its_own_button_and_escape_closes_the_popover(self, authed_page: Page, app_url: str) -> None:
        api = _episode_api()
        fx.install(authed_page, api)
        _open_adjust(authed_page, app_url, api)

        authed_page.locator("[data-suggest='intro'] .insp-sugg-btn").click()
        pop = authed_page.locator(".insp-sugg-pop")
        expect(pop.locator(".insp-sugg-title")).to_have_text("Intro times found for this file")
        expect(pop.locator(".insp-sugg-hint")).to_have_text(
            "Pick one to put its times in the intro. Nothing is sent until you save."
        )
        authed_page.keyboard.press("Escape")
        expect(pop).to_have_count(0)

        authed_page.locator("[data-suggest='intro'] .insp-sugg-btn").click()
        authed_page.locator(".insp-sugg-row", has_text="IntroDB").click()
        expect(authed_page.locator("[data-edge='intro-start'] input")).to_have_value("2:40")
        expect(authed_page.locator("[data-edge='intro-end'] input")).to_have_value("2:55")
        expect(authed_page.locator("[data-adjust='credits'] .insp-adjust-range")).to_have_text("24:59 → end of file")
        assert api.saves == []

    def test_a_candidate_with_its_own_end_stops_running_to_the_end(self, authed_page: Page, app_url: str) -> None:
        file, item = fx.checked_episode()
        item["evidence"] += [
            fx.evidence_row("theintrodb", "credits", 1_500_000, 1_600_000),
            fx.evidence_row("skipdb", "credits", 1_620_000, None),
        ]
        api = fx.api_with((file, item))
        fx.install(authed_page, api)
        _open_adjust(authed_page, app_url, api)
        to_end = authed_page.locator("#inspToEnd-credits")
        expect(to_end).to_be_checked()
        section = authed_page.locator("[data-section='1'] .insp-sec-head input")

        authed_page.locator("[data-suggest='credits-0'] .insp-sugg-btn").click()
        authed_page.locator(".insp-sugg-row", has_text="TheIntroDB").click()
        expect(to_end).not_to_be_checked()
        expect(section.nth(0)).to_have_value("25:00")
        expect(section.nth(1)).to_have_value("26:40")

        # A candidate with no end runs to the end of the file again.
        authed_page.locator("[data-suggest='credits-0'] .insp-sugg-btn").click()
        authed_page.locator(".insp-sugg-row", has_text="SkipDB").click()
        expect(section.first).to_have_value("27:00")
        expect(to_end).to_be_checked()
        expect(authed_page.locator("[data-adjust='credits'] .insp-adjust-range")).to_have_text("27:00 → end of file")

    def test_a_candidate_running_to_the_end_replaces_a_fixed_end(self, authed_page: Page, app_url: str) -> None:
        api = fx.InspectorApi()
        file, item = fx.checked_episode()
        item["decisions"]["credits"]["markers"][0]["end_ms"] = 1_560_000
        item["evidence"].append(fx.evidence_row("introdb", "credits", 1_502_000, None))
        api.add(file, item, fx.default_kinds(fx.EPISODE))
        fx.install(authed_page, api)
        _open_adjust(authed_page, app_url, api)
        shown = authed_page.locator("[data-adjust='credits'] .insp-adjust-range")
        expect(shown).to_have_text("24:59 → 26:00")
        authed_page.locator("[data-suggest='credits-0'] .insp-sugg-btn").click()

        authed_page.locator(".insp-sugg-row").filter(has_text="IntroDB").click()

        expect(shown).to_have_text("25:02 → end of file")

    def test_a_click_outside_closes_the_popover(self, authed_page: Page, app_url: str) -> None:
        api = _episode_api()
        fx.install(authed_page, api)
        _open_adjust(authed_page, app_url, api)

        authed_page.locator("[data-suggest='credits-0'] .insp-sugg-btn").click()
        expect(authed_page.locator(".insp-sugg-pop")).to_be_visible()
        authed_page.locator("#inspAdjustPanel .insp-adjust-title").click()
        expect(authed_page.locator(".insp-sugg-pop")).to_have_count(0)
