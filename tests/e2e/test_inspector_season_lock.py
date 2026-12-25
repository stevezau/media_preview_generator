"""E2E: the Inspector's Whole season view, Publish season, and Lock / Back to automatic.

The season view reads ``GET /api/markers/season`` and queues ``POST /api/markers/season/publish``; Lock sends the
decided times unchanged through ``POST /api/markers/item/markers`` (save = lock + publish) and Back to automatic is
``DELETE`` on the same route. Every write's body is asserted.
"""

from __future__ import annotations

import re
from urllib.parse import parse_qs, urlparse

import pytest
from playwright.sync_api import Page, expect

from . import _inspector_fixtures as fx

LOCK_TIP = "Keep these times exactly as they are. Later checks won't change them, and your servers get them now."
UNLOCK_TIP = (
    "Let later checks set these times again. Your servers keep what they show until the next Intro & Credits job."
)


def _locked_episode() -> fx.InspectorApi:
    api = fx.InspectorApi()
    file, item = fx.checked_episode()
    item["decisions"]["credits"]["markers"][0].update(locked=True, decided_by=["user"])
    api.add(file, item, fx.default_kinds(fx.EPISODE))
    return api


@pytest.mark.e2e
class TestWholeSeason:
    def test_the_toggle_shows_every_episode_on_one_scale(self, authed_page: Page, app_url: str) -> None:
        api = fx.install(authed_page)
        fx.open_file(authed_page, app_url, fx.EPISODE)
        expect(authed_page.locator("#inspScopeEpisode")).to_have_attribute("aria-pressed", "true")
        authed_page.locator("#inspScopeSeason").click()

        season = authed_page.locator("#inspSeason")
        expect(season.locator(".insp-season-title")).to_have_text("Season 1 · 10 episodes")
        expect(season.locator("#inspSeasonSub")).to_have_text(
            "8 have an intro · 8 have credits · 9 not on every server yet"
        )
        expect(season.locator(".insp-season-head > div:not(.insp-axis)")).to_have_text(
            ["Ep", "Intro", "Credits", "From", "Servers"]
        )
        # One scale for the whole season, to the longest episode; a tick that would touch the end label is left out.
        expect(season.locator(".insp-season-head .insp-axis span:visible")).to_have_text(
            ["0:00", "5:00", "10:00", "15:00", "20:00", "28:30"]
        )
        assert api.season_requests == [fx.EPISODE]
        assert parse_qs(urlparse(authed_page.url).query) == {"path": [fx.EPISODE], "view": ["season"]}
        rows = season.locator("button.insp-season-row")
        expect(rows).to_have_count(10)
        expect(rows.nth(0)).to_have_class("insp-season-row is-current")
        expect(rows.nth(0).locator(".insp-season-ep")).to_have_text("E01")
        expect(rows.nth(0).locator(".insp-season-time")).to_have_text(["2:45-2:59", "24:59 → end"])
        expect(rows.nth(1).locator(".insp-mini-chip.is-locked")).to_have_text("Locked by you")
        expect(rows.nth(3).locator(".insp-season-time")).to_have_text(["—", "24:53 → end"])
        expect(rows.nth(6).locator(".insp-season-chips")).to_have_text("Not checked yet")
        expect(rows.nth(9).locator(".insp-season-time")).to_have_text(["3:03-3:17", "—"])
        expect(rows.nth(9).locator(".insp-season-time").nth(1)).to_have_attribute(
            "title", "Sources disagree: chapters, credits_text"
        )
        chip = rows.nth(0).locator(".insp-season-chips .insp-mini-chip")
        expect(chip).to_have_text("Season audio 9/10 +1")
        expect(chip).to_have_attribute("title", "Season audio 9/10 · Chapters")
        expect(rows.nth(0).locator(".insp-dot-item")).to_have_text(["P", "J"])
        expect(rows.nth(2).locator(".insp-dot-waiting")).to_have_attribute(
            "title", "Jellyfin: Waiting for Jellyfin to add the file"
        )
        # One scale: the longest episode's track fills the lane, a shorter one's doesn't.
        widths = [rows.nth(i).locator(".insp-season-track").evaluate("n => n.style.width") for i in (1, 2)]
        assert widths[0] == "100%" and float(widths[1].rstrip("%")) < 100
        expect(rows.nth(0).locator(".insp-bar-intro")).to_have_count(1)
        expect(rows.nth(0).locator(".insp-bar-credits")).to_have_count(1)
        # The episode view's own cards are away while the season is on show.
        expect(authed_page.locator("#inspTiles")).to_have_count(0)
        expect(authed_page.locator("#inspTimeline")).to_have_count(0)
        fx.screenshot(authed_page, "11-whole-season")

    def test_a_row_opens_that_episode(self, authed_page: Page, app_url: str) -> None:
        api = fx.InspectorApi()
        file, item = fx.checked_episode()
        api.add(file, item, fx.default_kinds(fx.EPISODE))
        target = fx.season_payload()["episodes"][2]["path"]
        api.add({**file, "canonical_path": target, "title": "Blood Legacy (2024) · S01E03"}, item)
        fx.install(authed_page, api)
        fx.open_file(authed_page, app_url, fx.EPISODE, view="season")
        row = authed_page.locator("#inspSeason button.insp-season-row").nth(2)
        expect(row).to_have_attribute("data-path", target)
        row.click()

        expect(authed_page.locator("#inspTitle")).to_have_text("Blood Legacy")
        expect(authed_page.locator("#inspTitleSub")).to_have_text("2024 · S01E03")
        expect(authed_page.locator("#inspPath")).to_have_text(target)
        assert parse_qs(urlparse(authed_page.url).query) == {"path": [target]}
        expect(authed_page.locator("#inspScopeEpisode")).to_have_attribute("aria-pressed", "true")
        expect(authed_page.locator("#inspSeason")).to_have_count(0)

    def test_publish_season_queues_the_season_job(self, authed_page: Page, app_url: str) -> None:
        api = fx.install(authed_page)
        fx.open_file(authed_page, app_url, fx.EPISODE, view="season")
        publish = authed_page.locator("#inspPublishSeason")
        expect(publish).to_have_text("Publish 9 to 2 servers")
        expect(publish.locator("xpath=following-sibling::button[contains(@class,'info-icon')]")).to_have_attribute(
            "aria-label", re.compile(r"^Sends decided episodes to every server")
        )

        with authed_page.expect_response(lambda r: r.url.endswith("/api/markers/season/publish")):
            publish.click()
        assert api.season_publishes == [{"path": fx.EPISODE}]
        expect(authed_page.locator("#toastBody")).to_contain_text("Pending")
        expect(authed_page.locator("#inspJobBanner")).to_contain_text("Pending for this file: Intro & Credits job")

    def test_another_file_opened_during_a_publish_has_its_button(self, authed_page: Page, app_url: str) -> None:
        api = fx.install(authed_page)
        api.hold_writes = {"publish"}
        fx.open_file(authed_page, app_url, fx.EPISODE, view="season")
        publish = authed_page.locator("#inspPublishSeason")
        publish.click()
        expect(publish).to_have_text("Publishing…")

        authed_page.locator("#inspShowResults").click()
        authed_page.locator("#inspQuery").fill(fx.FILM)
        authed_page.locator("#inspQuery").press("Enter")
        expect(authed_page.locator("#inspPath")).to_have_text(fx.FILM)
        authed_page.go_back()
        authed_page.go_back()

        expect(authed_page.locator("#inspPath")).to_have_text(fx.EPISODE)
        expect(publish).to_be_enabled()
        expect(publish).to_contain_text("to 2 servers")

    @pytest.mark.parametrize(("ready", "on"), [(0, True), (9, False)])
    def test_publish_is_off_with_nothing_ready_or_no_server_on(
        self, authed_page: Page, app_url: str, ready: int, on: bool
    ) -> None:
        api = fx.install(authed_page)
        api.season = fx.season_payload(ready=ready, markers_on=on)
        fx.open_file(authed_page, app_url, fx.EPISODE, view="season")
        expect(authed_page.locator("#inspPublishSeason")).to_be_disabled()

    def test_a_big_season_says_how_many_of_its_episodes_it_lists(self, authed_page: Page, app_url: str) -> None:
        api = fx.install(authed_page)
        api.season = fx.season_payload(total=60)
        fx.open_file(authed_page, app_url, fx.EPISODE, view="season")
        expect(authed_page.locator("#inspSeason .insp-season-title")).to_have_text(
            "Season 1 · 60 episodes (showing the 10 nearest)"
        )

    def test_a_film_has_no_season_toggle(self, authed_page: Page, app_url: str) -> None:
        fx.install(authed_page)
        fx.open_file(authed_page, app_url, fx.FILM)
        expect(authed_page.locator("#inspScopeSeason")).to_have_count(0)


@pytest.mark.e2e
class TestLock:
    def test_lock_sends_the_decided_times_unchanged(self, authed_page: Page, app_url: str) -> None:
        api = fx.install(authed_page)
        fx.open_file(authed_page, app_url, fx.EPISODE)
        lock = authed_page.locator("#inspLock")
        expect(lock).to_have_text("Lock")
        # Beside Adjust, with a tooltip saying what it does.
        expect(lock.locator("xpath=following-sibling::button[contains(@class,'info-icon')]")).to_have_attribute(
            "aria-label", LOCK_TIP
        )
        lock.click()
        confirm = authed_page.locator("#inspLockConfirmRow")
        expect(confirm.locator(".insp-confirm-title")).to_have_text(
            "Lock these times? Intro 2:45-2:59 · Credits 24:59 → end"
        )
        expect(confirm).to_contain_text("They go to Plex and Jellyfin now")
        fx.screenshot(authed_page, "20-lock-confirm")

        with authed_page.expect_response(fx.is_save):
            authed_page.locator("#inspLockConfirm").click()
        assert api.saves == [
            {
                "path": fx.EPISODE,
                "markers": [
                    {"type": "intro", "start_ms": 165_000, "end_ms": 179_000},
                    {"type": "credits", "start_ms": 1_499_000, "end_ms": None},
                ],
            }
        ]
        expect(authed_page.locator("#toastBody")).to_contain_text("has them now.")

    def test_a_refused_lock_says_why_and_can_be_tried_again(self, authed_page: Page, app_url: str) -> None:
        api = fx.install(authed_page)
        api.answers["save"] = (409, {"error": "The file changed on disk since this page read it"})
        fx.open_file(authed_page, app_url, fx.EPISODE)
        authed_page.locator("#inspLock").click()
        authed_page.locator("#inspLockConfirm").click()

        expect(authed_page.locator("#toastTitle")).to_have_text("Couldn't lock these times")
        expect(authed_page.locator("#toastBody")).to_have_text("The file changed on disk since this page read it")
        expect(authed_page.locator("#inspLock")).to_have_text("Lock")
        expect(authed_page.locator("#inspLock")).to_be_enabled()

    def test_lock_sends_every_credits_section(self, authed_page: Page, app_url: str) -> None:
        file, item = fx.checked_episode()
        item["decisions"]["credits"]["markers"] = [
            fx.marker("credits", 1_499_000, 1_540_000, ["chapters"]),
            fx.marker("credits", 1_560_000, fx.EPISODE_MS, ["credits_text"]),
        ]
        api = fx.install(authed_page, fx.api_with((file, item)))
        fx.open_file(authed_page, app_url, fx.EPISODE)
        authed_page.locator("#inspLock").click()
        with authed_page.expect_response(fx.is_save):
            authed_page.locator("#inspLockConfirm").click()

        assert api.saves == [
            {
                "path": fx.EPISODE,
                "markers": [
                    {"type": "intro", "start_ms": 165_000, "end_ms": 179_000},
                    {"type": "credits", "start_ms": 1_499_000, "end_ms": 1_540_000},
                    {"type": "credits", "start_ms": 1_560_000, "end_ms": None},
                ],
            }
        ]

    def test_leave_them_sends_nothing(self, authed_page: Page, app_url: str) -> None:
        api = fx.install(authed_page)
        fx.open_file(authed_page, app_url, fx.EPISODE)
        authed_page.locator("#inspLock").click()
        authed_page.get_by_role("button", name="Leave them as they are").click()
        expect(authed_page.locator("#inspLockConfirmRow")).to_have_count(0)
        assert api.saves == []

    def test_lock_leaves_out_a_type_no_server_can_show(self, authed_page: Page, app_url: str) -> None:
        file, item = fx.checked_episode()
        item["decisions"]["recap"] = {
            "status": "decided",
            "reason": "",
            "markers": [
                {"type": "recap", "start_ms": 0, "end_ms": 60_000, "decided_by": ["chapters"], "locked": False}
            ],
            "proposed": None,
            "shortened_by": None,
        }
        item["servers"][1]["markers_enabled"] = False
        api = fx.InspectorApi()
        api.add(file, item, fx.default_kinds(fx.EPISODE))
        fx.install(authed_page, api)
        fx.open_file(authed_page, app_url, fx.EPISODE)
        authed_page.locator("#inspLock").click()
        with authed_page.expect_response(fx.is_save):
            authed_page.locator("#inspLockConfirm").click()
        assert [m["type"] for m in api.saves[0]["markers"]] == ["intro", "credits"]

    def test_a_locked_file_offers_back_to_automatic_instead(self, authed_page: Page, app_url: str) -> None:
        api = fx.install(authed_page, _locked_episode())
        fx.open_file(authed_page, app_url, fx.EPISODE)
        expect(authed_page.locator("#inspLock")).to_have_count(0)
        unlock = authed_page.locator("#inspUnlock")
        expect(unlock).to_have_text("Back to automatic")
        expect(unlock.locator("xpath=following-sibling::button[contains(@class,'info-icon')]")).to_have_attribute(
            "aria-label", UNLOCK_TIP
        )
        expect(authed_page.locator("#inspLocked .insp-ev-found")).to_have_text("Credits 24:59 → end")
        expect(authed_page.locator("#inspLocked .insp-ev-note")).to_have_text("Locked · later checks keep them")
        expect(authed_page.locator("#inspLockedChip")).to_have_text("Locked by you")
        expect(authed_page.locator("#inspTiles [data-tile='found'] .insp-stat-sub")).to_have_text(
            "From Season audio · Credits set by you"
        )
        fx.screenshot(authed_page, "08-locked")
        unlock.click()
        confirm = authed_page.locator("#inspUnlockConfirmRow")
        expect(confirm.locator(".insp-confirm-title")).to_have_text("Back to automatic?")
        expect(confirm.locator(".insp-small")).to_have_text(
            "Your times stay on your servers until the next check decides again and may move them."
        )
        fx.screenshot(authed_page, "21-unlock-confirm")

        authed_page.get_by_role("button", name="Keep them locked").click()
        expect(authed_page.locator("#inspUnlockConfirm")).to_have_count(0)
        unlock.click()
        with authed_page.expect_response(fx.is_unlock):
            authed_page.locator("#inspUnlockConfirm").click()
        assert api.unlocks == [{"path": fx.EPISODE, "types": ["credits"]}]
        assert api.saves == []

    def test_lock_adjust_and_reset_wait_while_adjusting(self, authed_page: Page, app_url: str) -> None:
        fx.install(authed_page)
        fx.open_file(authed_page, app_url, fx.EPISODE)
        authed_page.get_by_role("button", name="Adjust", exact=True).click()
        expect(authed_page.locator("#inspLock")).to_be_disabled()
        expect(authed_page.locator("#inspAdjust")).to_have_text("Adjusting…")
        expect(authed_page.locator("#inspAdjust")).to_be_disabled()
        expect(authed_page.locator("#inspReset")).to_be_disabled()

    def test_a_file_with_nothing_decided_has_no_lock(self, authed_page: Page, app_url: str) -> None:
        fx.install(authed_page)
        fx.open_file(authed_page, app_url, fx.UNDECIDED)
        expect(authed_page.locator("#inspLock")).to_have_count(0)
        expect(authed_page.locator("#inspUnlock")).to_have_count(0)
