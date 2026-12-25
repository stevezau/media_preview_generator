"""E2E: the Inspector's behaviours past the happy path — failed and in-flight saves, the re-read after a save, the
save-result toast, Adjust's switches, refusals and add cards, Back to automatic, the
header actions failing, the /jobs socket, read failures, a late answer, the servers card and rows in every plan, the
evidence notes, search edge cases, a preview-only open, tooltips, and Adjust's frame reads.

The API is mocked by ``_inspector_fixtures.install``; every write's body is asserted, and every failure is an answer
the real route gives (a status and an ``error``).
"""

from __future__ import annotations

import copy
import os
import re
from collections.abc import Callable
from urllib.parse import parse_qs, quote, urlparse

import pytest
from playwright.sync_api import Page, Route, expect

from media_preview_generator.markers.models import MAX_CREDITS_SPANS

from . import _inspector_fixtures as fx
from ._helpers import _SOCKET_STUB, _emit, settle, wait_until


def _no_preview(file: dict) -> dict:
    file["preview"] = None
    for row in file["previews"]:
        row.update(exists=False, frame_count=None)
    return file


def _locked(item: dict, *types: str) -> dict:
    out = copy.deepcopy(item)
    for t in types:
        out["decisions"][t]["markers"][0].update(locked=True, decided_by=["user"])
    return out


@pytest.mark.e2e
class TestSaving:
    """A failed save, a save in flight, the re-read after a save, and the save-result toast."""

    def test_a_failed_adjust_save_keeps_the_edit_and_can_be_sent_again(self, authed_page: Page, app_url: str) -> None:
        api = fx.install(authed_page)
        api.answers["save"] = (409, {"error": "The file changed on disk since this page read it"})
        fx.open_file(authed_page, app_url, fx.EPISODE)
        authed_page.locator("#inspAdjust").click()
        authed_page.locator("[data-edge='intro-start']").get_by_role(
            "button", name="Move the intro start one second later"
        ).click()

        save = authed_page.locator("#inspAdjustSave")
        with authed_page.expect_response(fx.is_save):
            save.click()
        panel = authed_page.locator("#inspAdjustPanel")
        expect(panel.locator(".insp-adjust-problem")).to_have_text(
            "Couldn't save these times: The file changed on disk since this page read it"
        )
        expect(save).to_be_enabled()
        expect(save).to_have_text("Save and send to Plex and Jellyfin")
        expect(authed_page.locator("[data-edge='intro-start'] input")).to_have_value("2:46")
        expect(panel.locator("[data-adjust='intro'] .insp-adjust-range")).to_have_text("2:46 → 2:59")
        expect(panel.locator("[data-adjust='credits'] .insp-adjust-range")).to_have_text("24:59 → end of file")
        sent = {
            "path": fx.EPISODE,
            "markers": [
                {"type": "intro", "start_ms": 166_000, "end_ms": 179_000},
                {"type": "credits", "start_ms": 1_499_000, "end_ms": None},
            ],
        }
        assert api.saves == [sent]
        assert api.item_requests == [fx.EPISODE]

        del api.answers["save"]
        with authed_page.expect_response(fx.is_save):
            save.click()
        expect(authed_page.locator("#inspAdjustPanel")).to_have_count(0)
        assert api.saves == [sent, sent]

    def test_adjust_save_in_flight_says_sending_and_waits(self, authed_page: Page, app_url: str) -> None:
        api = fx.install(authed_page)
        api.hold_writes = {"save"}
        fx.open_file(authed_page, app_url, fx.EPISODE)
        authed_page.locator("#inspAdjust").click()
        save = authed_page.locator("#inspAdjustSave")
        save.click()

        expect(save).to_have_text("Sending…")
        expect(save).to_be_disabled()
        wait_until(authed_page, lambda: len(api.saves) == 1)
        api.release_writes()
        expect(authed_page.locator("#inspAdjustPanel")).to_have_count(0)
        assert len(api.saves) == 1

    def test_after_a_save_the_editor_closes_and_the_file_is_read_again(self, authed_page: Page, app_url: str) -> None:
        file, item = fx.checked_episode()
        api = fx.api_with((file, item))
        api.after_save[fx.EPISODE] = _locked(item, "intro", "credits")
        fx.install(authed_page, api)
        fx.open_file(authed_page, app_url, fx.EPISODE)
        authed_page.locator("#inspAdjust").click()
        with authed_page.expect_response(fx.is_save):
            authed_page.locator("#inspAdjustSave").click()

        expect(authed_page.locator("#inspAdjustPanel")).to_have_count(0)
        expect(authed_page.locator("#inspLocked .insp-ev-found")).to_have_text("Intro 2:45-2:59 · Credits 24:59 → end")
        expect(authed_page.locator("#inspLocked .insp-ev-note")).to_have_text("Locked · later checks keep them")
        expect(authed_page.locator("#inspTiles [data-tile='found'] .insp-stat-sub")).to_have_text(
            "Set by you · later checks keep it"
        )
        expect(authed_page.locator("#inspLockedChip")).to_have_text("Locked by you")
        expect(authed_page.locator("#inspAdjust")).to_have_text("Adjust")
        expect(authed_page.locator("#inspUnlock")).to_be_enabled()
        expect(authed_page.locator("#toastTitle")).to_have_text("Saved")
        expect(authed_page.locator("#toastBody")).to_have_text("Plex has them now.")
        assert api.item_requests == [fx.EPISODE, fx.EPISODE]

    @pytest.mark.parametrize(
        ("rows", "message"),
        [
            ([fx.save_row("plex-1", "Plex", "plex")], "Plex has them now."),
            (
                [fx.save_row("plex-1", "Plex", "plex"), fx.save_row("jf-1", "Jellyfin", "jellyfin", "unchanged")],
                "Plex and Jellyfin have them now.",
            ),
            (
                [fx.save_row("jf-1", "Jellyfin", "jellyfin", "waiting")],
                "Your times are saved. Jellyfin gets them on the next job.",
            ),
            (
                [
                    fx.save_row("jf-1", "Jellyfin", "jellyfin", "waiting"),
                    fx.save_row("emby-1", "Emby", "emby", "failed"),
                ],
                "Your times are saved. Jellyfin and Emby get them on the next job.",
            ),
            (
                [fx.save_row("plex-1", "Plex", "plex", replaced_own=["credits"])],
                "Plex has them now. Replaced Plex's own marker. This server is set to keep Plex's, but a marker you "
                "adjust always wins.",
            ),
            (
                [
                    fx.save_row(
                        "emby-1",
                        "Emby",
                        "emby",
                        notes=[{"type": "credits", "field": "end", "note": "Emby skips to the end of the file"}],
                    )
                ],
                "Emby has them now. Your credits end wasn't sent to Emby. Emby skips to the end of the file, past any "
                "scene after the credits.",
            ),
            # A skipped row says nothing of its own, the same as an answer with no rows.
            ([fx.save_row("plex-1", "Plex", "plex", "skipped")], "Saved."),
        ],
        ids=["written", "two-took", "waiting", "waiting-and-failed", "replaced-own", "emby-end-note", "skipped"],
    )
    def test_the_toast_says_what_each_server_did(
        self, authed_page: Page, app_url: str, rows: list[dict], message: str
    ) -> None:
        api = fx.install(authed_page)
        api.answers["save"] = (200, fx.save_answer(fx.EPISODE, rows))
        fx.open_file(authed_page, app_url, fx.EPISODE)
        authed_page.locator("#inspAdjust").click()
        with authed_page.expect_response(fx.is_save):
            authed_page.locator("#inspAdjustSave").click()
        expect(authed_page.locator("#toastTitle")).to_have_text("Saved")
        expect(authed_page.locator("#toastBody")).to_have_text(message)


@pytest.mark.e2e
class TestAdjustEditing:
    """The runs-to-the-end switch, refusals, a non-time, add cards, nothing to send to, and a recap."""

    def test_turning_off_runs_to_the_end_gives_an_end_edge_that_is_sent(self, authed_page: Page, app_url: str) -> None:
        api = fx.install(authed_page)
        fx.open_file(authed_page, app_url, fx.EPISODE)
        authed_page.locator("#inspAdjust").click()
        switch = authed_page.locator("#inspToEnd-credits")
        expect(switch).to_be_checked()
        expect(authed_page.locator("[data-edge='credits-end']")).to_have_count(0)

        switch.click()
        # Ten seconds before the end of a 27:36 file.
        expect(authed_page.locator("[data-edge='credits-end'] input")).to_have_value("27:26")
        expect(authed_page.locator("[data-edge='credits-end'] .insp-adj-flag")).to_have_text("Credits end · 27:26")
        expect(authed_page.locator("#inspToEnd-credits")).not_to_be_checked()
        expect(authed_page.locator("[data-adjust='credits'] .insp-adjust-range")).to_have_text("24:59 → 27:26")
        expect(authed_page.locator("[data-adjust='intro'] .insp-adjust-range")).to_have_text("2:45 → 2:59")
        with authed_page.expect_response(fx.is_save):
            authed_page.locator("#inspAdjustSave").click()
        assert api.saves == [
            {
                "path": fx.EPISODE,
                "markers": [
                    {"type": "intro", "start_ms": 165_000, "end_ms": 179_000},
                    {"type": "credits", "start_ms": 1_499_000, "end_ms": 1_646_000},
                ],
            }
        ]

    def test_credits_ending_before_they_start_say_so_in_the_plural(self, authed_page: Page, app_url: str) -> None:
        fx.install(authed_page)
        fx.open_file(authed_page, app_url, fx.EPISODE)
        authed_page.locator("#inspAdjust").click()
        authed_page.locator("#inspToEnd-credits").uncheck()
        end = authed_page.locator("[data-edge='credits-end'] input")
        end.fill("24:00")
        end.press("Enter")

        expect(authed_page.locator("#inspAdjustPanel .insp-adjust-problem")).to_have_text(
            "The credits have to end after they start."
        )
        expect(authed_page.locator("#inspAdjustSave")).to_be_disabled()

    def test_an_intro_ending_before_it_starts_holds_save_back(self, authed_page: Page, app_url: str) -> None:
        api = fx.install(authed_page)
        fx.open_file(authed_page, app_url, fx.EPISODE)
        authed_page.locator("#inspAdjust").click()
        start = authed_page.locator("[data-edge='intro-start'] input")
        start.fill("3:10")
        start.press("Enter")

        panel = authed_page.locator("#inspAdjustPanel")
        expect(authed_page.locator("[data-edge='intro-start'] input")).to_have_value("3:10")
        expect(panel.locator("[data-adjust='intro'] .insp-adjust-range")).to_have_text("3:10 → 2:59")
        expect(panel.locator(".insp-adjust-problem")).to_have_text("The intro has to end after it starts.")
        expect(panel.locator(".insp-adjust-problem")).to_have_attribute("role", "alert")
        expect(authed_page.locator("#inspAdjustSave")).to_be_disabled()

        end = authed_page.locator("[data-edge='intro-end'] input")
        end.fill("3:20")
        end.press("Enter")
        expect(panel.locator(".insp-adjust-problem")).to_have_count(0)
        expect(authed_page.locator("#inspAdjustSave")).to_be_enabled()
        assert api.saves == []

    @pytest.mark.parametrize("typed", ["abc", "0:75"])
    def test_a_non_time_is_marked_and_changes_nothing(self, authed_page: Page, app_url: str, typed: str) -> None:
        api = fx.install(authed_page)
        fx.open_file(authed_page, app_url, fx.EPISODE)
        authed_page.locator("#inspAdjust").click()
        field = authed_page.locator("[data-edge='intro-start'] input")
        field.fill(typed)
        field.press("Enter")

        expect(field).to_have_class(re.compile(r"\bis-invalid\b"))
        expect(field).to_have_attribute("title", "Use m:ss, like 1:23.")
        expect(authed_page.locator("[data-adjust='intro'] .insp-adjust-range")).to_have_text("2:45 → 2:59")
        assert api.saves == []

    def test_adding_credits_starts_a_minute_before_the_end_and_runs_to_it(
        self, authed_page: Page, app_url: str
    ) -> None:
        file, item = fx.checked_episode()
        item["decisions"]["credits"] = fx.decision("no_evidence")
        api = fx.install(authed_page, fx.api_with((file, item)))
        fx.open_file(authed_page, app_url, fx.EPISODE)
        authed_page.locator("#inspAdjust").click()

        expect(authed_page.locator("[data-add='intro']")).to_have_count(0)
        expect(authed_page.locator("[data-add='credits']")).to_contain_text("Credits · not found")
        authed_page.locator("#inspAdd-credits").click()
        expect(authed_page.locator("[data-edge='credits-start'] input")).to_have_value("26:36")
        expect(authed_page.locator("#inspToEnd-credits")).to_be_checked()
        expect(authed_page.locator("[data-edge='credits-end']")).to_have_count(0)
        with authed_page.expect_response(fx.is_save):
            authed_page.locator("#inspAdjustSave").click()
        assert api.saves == [
            {
                "path": fx.EPISODE,
                "markers": [
                    {"type": "intro", "start_ms": 165_000, "end_ms": 179_000},
                    {"type": "credits", "start_ms": 1_596_000, "end_ms": None},
                ],
            }
        ]

    def test_adding_credits_to_a_file_shorter_than_a_minute_starts_at_zero(
        self, authed_page: Page, app_url: str
    ) -> None:
        file, item = fx.checked_episode()
        file["duration_ms"] = item["duration_ms"] = 40_000
        item["decisions"]["intro"] = fx.decision("no_evidence")
        item["decisions"]["credits"] = fx.decision("no_evidence")
        api = fx.install(authed_page, fx.api_with((file, item)))
        fx.open_file(authed_page, app_url, fx.EPISODE)
        authed_page.locator("#inspAdjust").click()

        authed_page.locator("#inspAdd-credits").click()
        with authed_page.expect_response(fx.is_save):
            authed_page.locator("#inspAdjustSave").click()

        assert api.saves == [{"path": fx.EPISODE, "markers": [{"type": "credits", "start_ms": 0, "end_ms": None}]}]

    def test_a_film_is_never_offered_an_intro(self, authed_page: Page, app_url: str) -> None:
        file, item = fx.undecided_film()
        item["decisions"]["credits"] = fx.decision(
            "decided", fx.marker("credits", 5_557_000, fx.UNDECIDED_MS, ["credits_text"])
        )
        item["decisions"]["intro"] = fx.decision("no_evidence")
        fx.install(authed_page, fx.api_with((file, item)))
        fx.open_file(authed_page, app_url, fx.UNDECIDED)
        authed_page.locator("#inspAdjust").click()
        expect(authed_page.locator("#inspAdjustPanel [data-adjust='credits']")).to_be_visible()
        expect(authed_page.locator("[data-add='intro']")).to_have_count(0)

    def test_a_type_no_enabled_server_can_show_gets_no_add_card(self, authed_page: Page, app_url: str) -> None:
        file, item = fx.checked_episode()
        item["decisions"]["intro"] = fx.decision("no_evidence")
        item["decisions"]["credits"] = fx.decision("no_evidence")
        item["servers"][0]["can_show"] = ["credits"]
        item["servers"][1]["markers_enabled"] = False
        fx.install(authed_page, fx.api_with((file, item)))
        fx.open_file(authed_page, app_url, fx.EPISODE)
        found = authed_page.locator("#inspTiles [data-tile='found']")
        expect(found.locator(".insp-stat-title")).to_have_text("Nothing found")
        expect(found.locator(".insp-stat-sub")).to_have_text(
            "No intro or credits were found. Adjust adds them by hand."
        )
        expect(authed_page.locator("#inspJumps button:disabled")).to_have_text(["No intro", "No credits"])
        authed_page.locator("#inspAdjust").click()

        expect(authed_page.locator("[data-add='credits']")).to_be_visible()
        expect(authed_page.locator("[data-add='intro']")).to_have_count(0)
        expect(authed_page.locator("#inspAdjustPanel .insp-adjust-summary")).to_have_text("Nothing to save yet")
        expect(authed_page.locator("#inspAdjustSave")).to_be_disabled()

    def test_with_intro_and_credits_off_everywhere_nothing_can_be_adjusted(
        self, authed_page: Page, app_url: str
    ) -> None:
        file, item = fx.checked_episode()
        for server in item["servers"]:
            server["markers_enabled"] = False
        api = fx.install(authed_page, fx.api_with((file, item)))
        fx.open_file(authed_page, app_url, fx.EPISODE)
        authed_page.locator("#inspAdjust").click()

        expect(authed_page.locator("[data-cant-adjust='intro']")).to_contain_text(
            "No server with Intro & Credits on for this file shows intros. Nothing to adjust."
        )
        expect(authed_page.locator("[data-cant-adjust='credits']")).to_contain_text("shows credits")
        expect(authed_page.locator("#inspAdjustPanel [data-adjust]")).to_have_count(0)
        expect(authed_page.locator("#inspAdjustPanel [data-add]")).to_have_count(0)
        expect(authed_page.locator("#inspAdjustPanel .insp-adjust-summary")).to_have_text("Nothing to save yet")
        save = authed_page.locator("#inspAdjustSave")
        expect(save).to_be_disabled()
        expect(save).to_have_text("Save and send to your servers")
        assert api.saves == []

    def test_editor_lists_and_keeps_every_credits_section(self, authed_page: Page, app_url: str) -> None:
        file, item = fx.checked_episode()
        item["decisions"]["credits"]["markers"] = [
            fx.marker("credits", 1_499_000, 1_540_000, ["chapters"]),
            fx.marker("credits", 1_560_000, fx.EPISODE_MS, ["credits_text"]),
        ]
        api = fx.install(authed_page, fx.api_with((file, item)))
        fx.open_file(authed_page, app_url, fx.EPISODE)
        authed_page.locator("#inspAdjust").click()

        expect(authed_page.locator("[data-adjust='credits'] .insp-sec")).to_have_count(2)
        expect(authed_page.locator("[data-adjust='credits'] .insp-adjust-range")).to_have_text(
            "24:59 → 25:40, 26:00 → end of file"
        )
        start = authed_page.locator("[data-edge='intro-start'] input")
        start.fill("2:50")
        start.press("Enter")
        with authed_page.expect_response(fx.is_save):
            authed_page.locator("#inspAdjustSave").click()
        assert api.saves == [
            {
                "path": fx.EPISODE,
                "markers": [
                    {"type": "intro", "start_ms": 170_000, "end_ms": 179_000},
                    {"type": "credits", "start_ms": 1_499_000, "end_ms": 1_540_000},
                    {"type": "credits", "start_ms": 1_560_000, "end_ms": None},
                ],
            }
        ]

    def test_add_a_credits_section(self, authed_page: Page, app_url: str) -> None:
        api = fx.install(authed_page)
        fx.open_file(authed_page, app_url, fx.EPISODE)
        authed_page.locator("#inspAdjust").click()
        add = authed_page.locator("#inspAddSection")
        expect(add).to_have_text("Add a credits section")
        # The only section runs to the end of the file, so nothing can come after it yet.
        expect(add).to_be_disabled()
        authed_page.locator("#inspToEnd-credits").uncheck()
        end = authed_page.locator("[data-edge='credits-end'] input")
        end.fill("26:00")
        end.press("Enter")
        expect(add).to_be_enabled()
        add.click()

        # Ten seconds after the last section ends, thirty seconds long.
        expect(authed_page.locator("[data-adjust='credits'] .insp-sec")).to_have_count(2)
        expect(authed_page.locator("[aria-label='Credits section 2 start time']")).to_have_value("26:10")
        expect(authed_page.locator("[aria-label='Credits section 2 end time']")).to_have_value("26:40")
        expect(authed_page.locator(".insp-sec.is-selected")).to_have_attribute("data-section", "2")
        with authed_page.expect_response(fx.is_save):
            authed_page.locator("#inspAdjustSave").click()
        assert api.saves == [
            {
                "path": fx.EPISODE,
                "markers": [
                    {"type": "intro", "start_ms": 165_000, "end_ms": 179_000},
                    {"type": "credits", "start_ms": 1_499_000, "end_ms": 1_560_000},
                    {"type": "credits", "start_ms": 1_570_000, "end_ms": 1_600_000},
                ],
            }
        ]

    def test_no_more_credits_sections_past_the_cap(self, authed_page: Page, app_url: str) -> None:
        file, item = fx.checked_episode()
        # One short of the cap, with room after the last one.
        item["decisions"]["credits"]["markers"] = [
            fx.marker("credits", 1_200_000 + i * 20_000, 1_210_000 + i * 20_000, ["chapters"])
            for i in range(MAX_CREDITS_SPANS - 1)
        ]
        fx.install(authed_page, fx.api_with((file, item)))
        fx.open_file(authed_page, app_url, fx.EPISODE)
        authed_page.locator("#inspAdjust").click()

        add = authed_page.locator("#inspAddSection")
        add.click()

        expect(authed_page.locator("[data-adjust='credits'] .insp-sec")).to_have_count(MAX_CREDITS_SPANS)
        expect(add).to_be_disabled()

    def test_remove_a_credits_section(self, authed_page: Page, app_url: str) -> None:
        file, item = fx.checked_episode()
        item["decisions"]["credits"]["markers"] = [
            fx.marker("credits", 1_499_000, 1_540_000, ["chapters"]),
            fx.marker("credits", 1_560_000, fx.EPISODE_MS, ["credits_text"]),
        ]
        api = fx.install(authed_page, fx.api_with((file, item)))
        fx.open_file(authed_page, app_url, fx.EPISODE)
        authed_page.locator("#inspAdjust").click()

        authed_page.get_by_role("button", name="Remove credits section 1").click()
        expect(authed_page.locator("[data-adjust='credits'] .insp-sec")).to_have_count(1)
        expect(authed_page.locator("[aria-label='Credits section 1 start time']")).to_have_value("26:00")
        # The last section left cannot be removed.
        expect(authed_page.get_by_role("button", name="Remove credits section 1")).to_be_disabled()
        with authed_page.expect_response(fx.is_save):
            authed_page.locator("#inspAdjustSave").click()
        assert api.saves == [
            {
                "path": fx.EPISODE,
                "markers": [
                    {"type": "intro", "start_ms": 165_000, "end_ms": 179_000},
                    {"type": "credits", "start_ms": 1_560_000, "end_ms": None},
                ],
            }
        ]

    def test_overlapping_sections_cant_save(self, authed_page: Page, app_url: str) -> None:
        file, item = fx.checked_episode()
        item["decisions"]["credits"]["markers"] = [
            fx.marker("credits", 1_499_000, 1_540_000, ["chapters"]),
            fx.marker("credits", 1_560_000, 1_600_000, ["credits_text"]),
        ]
        api = fx.install(authed_page, fx.api_with((file, item)))
        fx.open_file(authed_page, app_url, fx.EPISODE)
        authed_page.locator("#inspAdjust").click()
        save = authed_page.locator("#inspAdjustSave")
        expect(save).to_be_enabled()

        start = authed_page.locator("[aria-label='Credits section 2 start time']")
        start.fill("25:00")
        start.press("Enter")
        expect(authed_page.locator("#inspAdjustPanel .insp-adjust-problem")).to_have_text(
            "Credits sections overlap. Move one before saving."
        )
        expect(save).to_be_disabled()
        assert api.saves == []

        start = authed_page.locator("[aria-label='Credits section 2 start time']")
        start.fill("25:40")
        start.press("Enter")
        expect(save).to_be_enabled()
        with authed_page.expect_response(fx.is_save):
            save.click()
        assert api.saves[0]["markers"][1:] == [
            {"type": "credits", "start_ms": 1_499_000, "end_ms": 1_540_000},
            {"type": "credits", "start_ms": 1_540_000, "end_ms": 1_600_000},
        ]

    def test_only_the_last_section_can_run_to_the_end(self, authed_page: Page, app_url: str) -> None:
        file, item = fx.checked_episode()
        item["decisions"]["credits"]["markers"] = [
            fx.marker("credits", 1_499_000, 1_540_000, ["chapters"]),
            fx.marker("credits", 1_560_000, 1_600_000, ["credits_text"]),
        ]
        api = fx.install(authed_page, fx.api_with((file, item)))
        fx.open_file(authed_page, app_url, fx.EPISODE)
        authed_page.locator("#inspAdjust").click()

        switch = authed_page.locator("#inspToEnd-credits")
        expect(switch).to_have_count(1)
        expect(authed_page.locator(".insp-sec[data-section='2'] #inspToEnd-credits")).to_have_count(1)
        expect(authed_page.locator(".insp-sec[data-section='1'] .insp-toend")).to_have_count(0)
        switch.check()
        expect(authed_page.locator("[aria-label='Credits section 2 end time']")).to_have_count(0)
        expect(authed_page.locator("[data-adjust='credits'] .insp-adjust-range")).to_have_text(
            "24:59 → 25:40, 26:00 → end of file"
        )
        with authed_page.expect_response(fx.is_save):
            authed_page.locator("#inspAdjustSave").click()
        assert api.saves[0]["markers"][1:] == [
            {"type": "credits", "start_ms": 1_499_000, "end_ms": 1_540_000},
            {"type": "credits", "start_ms": 1_560_000, "end_ms": None},
        ]

    def test_a_recap_jellyfin_shows_is_edited_and_sent(self, authed_page: Page, app_url: str) -> None:
        file, item = fx.checked_episode()
        item["decisions"]["recap"] = fx.decision("decided", fx.marker("recap", 0, 60_000, ["chapters"]))
        api = fx.install(authed_page, fx.api_with((file, item)))
        fx.open_file(authed_page, app_url, fx.EPISODE)
        authed_page.locator("#inspAdjust").click()

        expect(authed_page.locator("[data-edge='recap-start'] input")).to_have_value("0:00")
        expect(authed_page.locator("[data-edge='recap-end'] input")).to_have_value("1:00")
        expect(authed_page.locator("[data-cant-adjust='recap']")).to_have_count(0)
        expect(authed_page.locator("[data-adjust='recap'] .insp-adjust-range")).to_have_text("0:00 → 1:00")
        expect(authed_page.locator("#inspAdjustPanel .insp-adjust-title")).to_have_text(
            "Adjust intro, credits and recap"
        )
        with authed_page.expect_response(fx.is_save):
            authed_page.locator("#inspAdjustSave").click()
        assert api.saves == [
            {
                "path": fx.EPISODE,
                "markers": [
                    {"type": "intro", "start_ms": 165_000, "end_ms": 179_000},
                    {"type": "credits", "start_ms": 1_499_000, "end_ms": None},
                    {"type": "recap", "start_ms": 0, "end_ms": 60_000},
                ],
            }
        ]


@pytest.mark.e2e
class TestBackToAutomatic:
    """A refused unlock, and a successful one that reads the file again."""

    def test_a_refused_unlock_stays_locked(self, authed_page: Page, app_url: str) -> None:
        file, item = fx.checked_episode()
        api = fx.install(authed_page, fx.api_with((file, _locked(item, "credits"))))
        api.answers["unlock"] = (409, {"error": "These times changed since the page read them"})
        fx.open_file(authed_page, app_url, fx.EPISODE)

        authed_page.locator("#inspUnlock").click()
        with authed_page.expect_response(fx.is_unlock):
            authed_page.locator("#inspUnlockConfirm").click()
        expect(authed_page.locator("#toastTitle")).to_have_text("Couldn't go back to automatic")
        expect(authed_page.locator("#toastBody")).to_have_text("These times changed since the page read them")
        expect(authed_page.locator("#inspLocked .insp-ev-note")).to_have_text("Locked · later checks keep them")
        assert api.unlocks == [{"path": fx.EPISODE, "types": ["credits"]}]
        assert api.item_requests == [fx.EPISODE]

    def test_back_to_automatic_reads_the_file_again(self, authed_page: Page, app_url: str) -> None:
        file, item = fx.checked_episode()
        api = fx.api_with((file, _locked(item, "intro", "credits")))
        api.after_unlock[fx.EPISODE] = item
        fx.install(authed_page, api)
        fx.open_file(authed_page, app_url, fx.EPISODE)

        authed_page.locator("#inspUnlock").click()
        with authed_page.expect_response(fx.is_unlock):
            authed_page.locator("#inspUnlockConfirm").click()
        expect(authed_page.locator("#toastBody")).to_have_text("The next check decides these times again.")
        expect(authed_page.locator("#inspLocked")).to_have_count(0)
        expect(authed_page.locator("#inspLock")).to_be_visible()
        assert api.unlocks == [{"path": fx.EPISODE, "types": ["intro", "credits"]}]
        assert api.item_requests == [fx.EPISODE, fx.EPISODE]


@pytest.mark.e2e
class TestSharingLines:
    """What sharing did or will do with each type, one line per type."""

    def _open_with(
        self, page: Page, app_url: str, sharing: object, *, edit: Callable[[dict], None] | None = None
    ) -> None:
        file, item = fx.checked_episode()
        item = copy.deepcopy(item)
        item["sharing"] = sharing
        if edit:
            edit(item)
        fx.install(page, fx.api_with((file, item)))
        fx.open_file(page, app_url, fx.EPISODE)

    def test_sharing_off_shows_no_lines(self, authed_page: Page, app_url: str) -> None:
        self._open_with(authed_page, app_url, None)
        expect(authed_page.locator("#inspSharing")).to_have_count(0)

    def test_each_status_says_what_happened(self, authed_page: Page, app_url: str) -> None:
        self._open_with(
            authed_page,
            app_url,
            {
                "intro": {"status": "sent", "at": "2026-12-01T10:30:00+00:00", "detail": ""},
                "credits": {"status": "already_there", "at": "2026-12-01T10:30:00+00:00", "detail": ""},
                "recap": {"status": "from_source", "at": None, "detail": "TheIntroDB"},
                "preview": {"status": "refused", "at": None, "detail": "bad times"},
            },
        )
        lines = authed_page.locator("#inspSharing .insp-share-line")
        expect(lines).to_have_count(4)
        expect(lines.nth(0)).to_contain_text("Sent to TheIntroDB ")
        expect(lines.nth(1)).to_contain_text("Not sent: TheIntroDB already has credits for this episode")
        expect(lines.nth(2)).to_contain_text("Not sent: these times came from TheIntroDB")
        expect(lines.nth(3)).to_contain_text("Not sent: TheIntroDB turned it down (bad times)")

    @pytest.mark.parametrize(
        ("detail", "text"),
        [
            ("start", "Not sent: TheIntroDB reads credits that start at 0:00 as none."),
            ("credits", "Not sent: TheIntroDB takes credits of 5 s to 30 min."),
        ],
        ids=["starts_at_zero", "out_of_range"],
    )
    def test_the_credits_line_reads_as_a_plural(self, authed_page: Page, app_url: str, detail: str, text: str) -> None:
        self._open_with(authed_page, app_url, {"credits": {"status": "out_of_range", "at": None, "detail": detail}})

        expect(authed_page.locator("#inspSharing .insp-share-line[data-type='credits']")).to_contain_text(text)

    @pytest.mark.parametrize(
        ("share", "text"),
        [
            ({"status": "waiting", "at": "2099-01-01T00:00:00+00:00", "detail": ""}, "TheIntroDB: sends "),
            (
                {"status": "waiting", "at": "2020-01-01T00:00:00+00:00", "detail": ""},
                "TheIntroDB: sends with the next Intro & Credits job.",
            ),
            (
                {"status": "waiting", "at": "2020-01-01T00:00:00+00:00", "detail": "daily_limit", "resets_at": None},
                "TheIntroDB: daily limit reached, sends after the limit resets",
            ),
            (
                {
                    "status": "waiting",
                    "at": "2020-01-01T00:00:00+00:00",
                    "detail": "daily_limit",
                    "resets_at": "2026-12-11T14:32:00+00:00",
                },
                "TheIntroDB: daily limit reached, sends after ",
            ),
            (
                {"status": "sent", "at": "2026-12-01T10:30:00+00:00", "detail": "changed"},
                re.compile(r"Sent earlier times to TheIntroDB on .+\. The new times aren't sent\."),
            ),
            (
                {"status": "already_there", "at": None, "detail": "no_segment"},
                "Not sent: TheIntroDB has this episode marked as having no intro.",
            ),
            (
                {"status": "not_sure", "at": None, "detail": ""},
                "Not sent: no chapter in the file marks it. Set the times yourself to send them.",
            ),
            ({"status": "mine_only", "at": None, "detail": ""}, "Not sent: you chose to send only times you set."),
            (
                {"status": "episode_mismatch", "at": None, "detail": "different_episode"},
                "Not sent: TheIntroDB matches these episode numbers to a different episode than your server.",
            ),
            (
                {"status": "episode_mismatch", "at": None, "detail": "different_title"},
                "Not sent: TheIntroDB answered for a different title",
            ),
            (
                {"status": "refused", "at": None, "detail": "own_overlap"},
                "Not sent: it overlaps times you sent to TheIntroDB before.",
            ),
            (
                {"status": "refused", "at": None, "detail": "episode_not_found"},
                "Not sent: TheIntroDB can't find this episode with your server's numbers.",
            ),
            (
                {"status": "refused", "at": None, "detail": "media_not_found"},
                "Not sent: TheIntroDB can't find this title.",
            ),
            (
                {"status": "overlaps", "at": None, "detail": "credits"},
                "Not sent: it overlaps the credits, and TheIntroDB takes no overlapping sections.",
            ),
            (
                {"status": "out_of_range", "at": None, "detail": "intro"},
                "Not sent: TheIntroDB takes an intro of 5 s to 5 min.",
            ),
            (
                {"status": "several_spans", "at": None, "detail": ""},
                "Not sent: this app sends one section of each type.",
            ),
            ({"status": "copied", "at": None, "detail": "SkipDB"}, "Not sent: these times came from SkipDB"),
        ],
    )
    def test_the_intro_line_for_each_status(
        self, authed_page: Page, app_url: str, share: dict, text: str | re.Pattern[str]
    ) -> None:
        self._open_with(authed_page, app_url, {"intro": share})
        line = authed_page.locator("#inspSharing .insp-share-line[data-type='intro']")
        expect(line).to_contain_text(text)
        expect(authed_page.locator("#inspSharing .insp-share-line")).to_have_count(1)


@pytest.mark.e2e
class TestHeaderActions:
    """Regenerate and Re-detect failing, and both held back while one is on its way."""

    @pytest.mark.parametrize(
        ("button", "key", "title", "error"),
        [
            ("#inspRegenerate", "manual", "Couldn't regenerate the preview", "The job queue is full"),
            ("#inspRedetect", "redetect", "Couldn't check Intro & Credits", "A job is already checking this file"),
        ],
    )
    def test_a_refused_job_says_why_and_shows_no_banner(
        self, authed_page: Page, app_url: str, button: str, key: str, title: str, error: str
    ) -> None:
        api = fx.install(authed_page)
        api.answers[key] = (409, {"error": error})
        fx.open_file(authed_page, app_url, fx.EPISODE)
        url = "/api/jobs/manual" if key == "manual" else "/api/markers/item/redetect"
        with authed_page.expect_response(lambda r: r.url.endswith(url)):
            authed_page.locator(button).click()

        expect(authed_page.locator("#toastTitle")).to_have_text(title)
        expect(authed_page.locator("#toastBody")).to_have_text(error)
        expect(authed_page.locator("#inspJobBanner")).to_be_hidden()
        expect(authed_page.locator(button)).to_be_enabled()
        if key == "manual":
            assert api.manual_jobs == [{"file_paths": [fx.EPISODE], "force_regenerate": True, "priority": 1}]
        else:
            assert api.redetects == [{"path": fx.EPISODE}]

    @pytest.mark.parametrize(("button", "key"), [("#inspRegenerate", "manual"), ("#inspRedetect", "redetect")])
    def test_both_actions_wait_while_one_is_queueing(
        self, authed_page: Page, app_url: str, button: str, key: str
    ) -> None:
        api = fx.install(authed_page)
        api.hold_writes = {key}
        fx.open_file(authed_page, app_url, fx.EPISODE)
        authed_page.locator(button).click()

        expect(authed_page.locator("#inspRegenerate")).to_be_disabled()
        expect(authed_page.locator("#inspRedetect")).to_be_disabled()
        wait_until(authed_page, lambda: len(api.held_writes) == 1)
        api.release_writes()
        expect(authed_page.locator("#inspRegenerate")).to_be_enabled()
        expect(authed_page.locator("#inspRedetect")).to_be_enabled()
        expect(authed_page.locator("#inspJobBanner")).to_contain_text("Pending for this file")

    @pytest.mark.parametrize(("button", "key"), [("#inspRegenerate", "manual"), ("#inspRedetect", "redetect")])
    def test_a_late_queue_answer_puts_no_banner_on_the_next_file(
        self, authed_page: Page, app_url: str, button: str, key: str
    ) -> None:
        api = fx.install(authed_page)
        api.hold_writes = {key}
        fx.open_file(authed_page, app_url, fx.EPISODE)
        authed_page.locator(button).click()
        wait_until(authed_page, lambda: len(api.held_writes) == 1)

        authed_page.locator("#inspShowResults").click()
        authed_page.locator("#inspQuery").fill(fx.FILM)
        authed_page.locator("#inspQuery").press("Enter")
        expect(authed_page.locator("#inspTitle")).to_have_text("The Matrix")
        url = "/api/jobs/manual" if key == "manual" else "/api/markers/item/redetect"
        with authed_page.expect_response(lambda r: r.url.endswith(url)):
            api.release_writes()
        settle(authed_page)
        expect(authed_page.locator("#inspJobBanner")).to_be_hidden(timeout=1000)


@pytest.mark.e2e
class TestJobsSocket:
    """The /jobs socket's progress, completion, other files' jobs, and a job that touches this file."""

    @staticmethod
    def _running_job_api() -> fx.InspectorApi:
        file, item = fx.checked_episode()
        file["job"] = {
            "id": "job-9",
            "kind": "intro_credits",
            "status": "running",
            "name": "Intro & Credits: 1 file",
            "percent": 42.0,
        }
        return fx.api_with((file, item))

    @staticmethod
    def _open_with_socket(page: Page, app_url: str, api: fx.InspectorApi) -> None:
        page.add_init_script(_SOCKET_STUB)
        fx.install(page, api)
        fx.open_file(page, app_url, fx.EPISODE)

    def test_progress_for_the_tracked_job_updates_the_banner(self, authed_page: Page, app_url: str) -> None:
        self._open_with_socket(authed_page, app_url, self._running_job_api())
        sockets = authed_page.evaluate(
            "window.__inspectorSockets.map((s) => [s.namespace, s.options, Object.keys(s.handlers).sort()])"
        )
        assert sockets == [
            [
                "/jobs",
                {"transports": ["polling"], "reconnection": True},
                sorted(
                    [
                        "job_created",
                        "job_started",
                        "job_updated",
                        "job_completed",
                        "job_failed",
                        "job_cancelled",
                        "job_progress",
                        "worker_update",
                    ]
                ),
            ]
        ]
        text = authed_page.locator("#inspJobBanner .insp-banner-text")
        expect(text).to_have_text("Working on this file: Intro & Credits job “Intro & Credits: 1 file” · 42%")

        _emit(
            authed_page,
            "job_progress",
            {"job_id": "job-other", "progress": {"percent": 90, "current_file": "/data/tv/Other/Other - S01E01.mkv"}},
        )
        expect(text).to_have_text("Working on this file: Intro & Credits job “Intro & Credits: 1 file” · 42%")
        _emit(
            authed_page, "job_progress", {"job_id": "job-9", "progress": {"percent": 73.4, "current_file": fx.EPISODE}}
        )
        expect(text).to_have_text("Working on this file: Intro & Credits job “Intro & Credits: 1 file” · 73%")

    def test_the_tracked_job_ending_clears_the_banner_and_reads_the_file_again(
        self, authed_page: Page, app_url: str
    ) -> None:
        api = self._running_job_api()
        self._open_with_socket(authed_page, app_url, api)
        api.files[fx.EPISODE]["job"] = None
        with authed_page.expect_response(lambda r: "/api/markers/item?" in r.url):
            _emit(authed_page, "job_completed", {"id": "job-9", "kind": "intro_credits", "status": "completed"})
            expect(authed_page.locator("#inspJobBanner")).to_be_hidden()
        assert api.item_requests == [fx.EPISODE, fx.EPISODE]
        expect(authed_page.locator("#inspJobBanner")).to_be_hidden()

    def test_a_job_ending_in_the_season_view_reads_the_season_again(self, authed_page: Page, app_url: str) -> None:
        api = self._running_job_api()
        authed_page.add_init_script(_SOCKET_STUB)
        fx.install(authed_page, api)
        fx.open_file(authed_page, app_url, fx.EPISODE, view="season")
        expect(authed_page.locator("#inspSeason .insp-season-title")).to_be_visible()
        assert len(api.season_requests) == 1
        api.files[fx.EPISODE]["job"] = None

        _emit(authed_page, "job_completed", {"id": "job-9", "kind": "intro_credits", "status": "completed"})

        wait_until(authed_page, lambda: len(api.season_requests) == 2)

    def test_a_job_ending_while_adjusting_does_not_read_the_file_again(self, authed_page: Page, app_url: str) -> None:
        api = self._running_job_api()
        self._open_with_socket(authed_page, app_url, api)
        authed_page.locator("#inspAdjust").click()
        authed_page.clock.install()
        _emit(authed_page, "job_completed", {"id": "job-9", "kind": "intro_credits", "status": "completed"})
        expect(authed_page.locator("#inspJobBanner")).to_be_hidden()
        # The re-read would come 500 ms after the event; the edit in progress must survive it.
        fx.let_debounce_pass(authed_page)
        assert api.item_requests == [fx.EPISODE]
        expect(authed_page.locator("#inspAdjustPanel")).to_be_visible()

    def test_a_reconnect_reads_the_file_again_and_drops_a_finished_jobs_banner(
        self, authed_page: Page, app_url: str
    ) -> None:
        api = self._running_job_api()
        self._open_with_socket(authed_page, app_url, api)
        expect(authed_page.locator("#inspJobBanner")).to_be_visible()
        # The job ended while the socket was down, so no event says so.
        api.files[fx.EPISODE]["job"] = None

        authed_page.evaluate(
            "() => window.__inspectorSockets.forEach((s) => (s.ioHandlers.reconnect || []).forEach((fn) => fn()))"
        )

        expect(authed_page.locator("#inspJobBanner")).to_be_hidden()
        assert api.file_requests == [fx.EPISODE, fx.EPISODE]

    def test_a_job_on_another_file_is_ignored(self, authed_page: Page, app_url: str) -> None:
        file, item = fx.checked_episode()
        api = fx.api_with((file, item))
        self._open_with_socket(authed_page, app_url, api)
        other = {"file_paths": ["/data/tv/Other/Other - S01E01.mkv"]}
        _emit(
            authed_page,
            "job_updated",
            {"id": "job-x", "kind": "previews", "status": "running", "library_name": "Other", "config": other},
        )
        expect(authed_page.locator("#inspJobBanner")).to_be_hidden()
        authed_page.clock.install()
        _emit(authed_page, "job_completed", {"id": "job-x", "kind": "previews", "config": other})
        fx.let_debounce_pass(authed_page)
        assert api.item_requests == [fx.EPISODE]
        expect(authed_page.locator("#inspJobBanner")).to_be_hidden()

    @pytest.mark.parametrize(
        ("event", "touch", "suffix"),
        [
            ("job_updated", {"config": {"file_paths": [fx.EPISODE]}, "progress": {"percent": 12}}, " · 12%"),
            ("job_created", {"config": {"webhook_paths": [fx.EPISODE]}}, ""),
            ("job_started", {"progress": {"percent": 30, "current_file": fx.EPISODE}}, " · 30%"),
        ],
        ids=["file_paths", "webhook_paths", "current_file"],
    )
    def test_a_job_that_touches_this_file_shows_the_banner(
        self, authed_page: Page, app_url: str, event: str, touch: dict, suffix: str
    ) -> None:
        file, item = fx.checked_episode()
        self._open_with_socket(authed_page, app_url, fx.api_with((file, item)))
        expect(authed_page.locator("#inspJobBanner")).to_be_hidden()
        _emit(
            authed_page,
            event,
            {"id": "job-7", "kind": "previews", "status": "running", "library_name": "Nightly scan", **touch},
        )
        banner = authed_page.locator("#inspJobBanner")
        expect(banner.locator(".insp-banner-text")).to_have_text(
            f"Working on this file: Preview job “Nightly scan”{suffix}"
        )
        expect(banner.get_by_role("link", name="Open on the Dashboard")).to_have_attribute("href", "/?job=job-7")

    def test_a_scan_worker_on_this_file_shows_the_banner(self, authed_page: Page, app_url: str) -> None:
        """A scan's job events name no files; its workers' rows do."""
        file, item = fx.checked_episode()
        job = {"id": "job-9", "kind": "previews", "status": "running", "library_name": "Nightly scan", "progress": {}}
        authed_page.route("**/api/jobs/job-9", lambda route: route.fulfill(json=job))
        self._open_with_socket(authed_page, app_url, fx.api_with((file, item)))
        banner = authed_page.locator("#inspJobBanner")
        expect(banner).to_be_hidden()

        rows = [{"job_id": "job-8", "current_file": "/data/x.mkv"}, {"job_id": "job-9", "current_file": fx.EPISODE}]
        _emit(authed_page, "worker_update", {"workers": rows})

        expect(banner.locator(".insp-banner-text")).to_have_text("Working on this file: Preview job “Nightly scan”")


@pytest.mark.e2e
class TestReadFailures:
    """Intro & Credits unreadable, the file unreadable, a late answer, and an unknown length."""

    def test_intro_and_credits_unreadable_offers_a_check(self, authed_page: Page, app_url: str) -> None:
        file, _item = fx.checked_episode()
        fx.install(authed_page, fx.api_with((file, (502, {"error": "Plex timed out"}))))
        fx.open_file(authed_page, app_url, fx.EPISODE)
        card = authed_page.locator("#inspItemError")
        expect(card.locator(".insp-card-heading")).to_have_text("Couldn't read Intro & Credits for this file")
        expect(card.locator(".insp-item-error")).to_have_text("Plex timed out")
        expect(authed_page.locator("#inspTiles [data-tile='found'] .insp-stat-sub")).to_have_text("Plex timed out")
        expect(authed_page.locator("#inspStrip .insp-lane[data-lane='found']")).to_have_text(
            "Couldn't read Intro & Credits for this file"
        )
        expect(authed_page.locator("#inspRedetect")).to_have_text("Check Intro & Credits now")
        expect(authed_page.locator("#inspAdjust")).to_have_count(0)
        expect(authed_page.locator("#inspLock")).to_have_count(0)

    def test_a_late_answer_does_not_replace_the_file_now_open(self, authed_page: Page, app_url: str) -> None:
        api = fx.install(authed_page)
        api.hold_paths = {fx.FILM}
        authed_page.goto(f"{app_url}/inspector?path={quote(fx.FILM)}")
        expect(authed_page.locator("#inspLoading")).to_be_visible()
        wait_until(authed_page, lambda: fx.FILM in api.held_paths)

        authed_page.locator("#inspShowResults").click()
        authed_page.locator("#inspQuery").fill(fx.EPISODE)
        authed_page.locator("#inspQuery").press("Enter")
        expect(authed_page.locator("#inspTitle")).to_have_text("Blood Legacy")
        found = authed_page.locator("#inspTiles [data-tile='found'] [data-type='intro']")
        expect(found).to_have_text("Intro 2:45-2:59")

        with authed_page.expect_response(
            lambda r: "/api/inspector/file?" in r.url and parse_qs(urlparse(r.url).query).get("path") == [fx.FILM]
        ):
            api.release_path(fx.FILM)
        settle(authed_page)
        expect(authed_page.locator("#inspTitle")).to_have_text("Blood Legacy")
        expect(authed_page.locator("#inspPath")).to_have_text(fx.EPISODE)
        expect(found).to_have_text("Intro 2:45-2:59")
        assert parse_qs(urlparse(authed_page.url).query) == {"path": [fx.EPISODE]}

    def test_a_file_of_unknown_length_has_no_timeline_or_adjust(self, authed_page: Page, app_url: str) -> None:
        file, item = fx.checked_episode()
        _no_preview(file)
        file["duration_ms"] = None
        item["duration_ms"] = None
        fx.install(authed_page, fx.api_with((file, item)))
        fx.open_file(authed_page, app_url, fx.EPISODE)
        expect(authed_page.locator("#inspTimeline .insp-empty-strip")).to_have_text(
            "This file's length isn't known yet, so there is no timeline. Checking Intro & Credits reads it."
        )
        expect(authed_page.locator("#inspRedetect")).to_be_visible()
        expect(authed_page.locator("#inspAdjust")).to_have_count(0)
        expect(authed_page.locator("#inspStrip")).to_have_count(0)


def _plan_cells() -> list[tuple[str, str, str, str, str, str | None]]:
    return [
        (
            "will_replace",
            "plex-1",
            "Plex",
            "plex",
            "Intro & Credits: the next job replaces what it shows",
            "Plex shows other times; the next job replaces them.",
        ),
        (
            "will_remove",
            "plex-1",
            "Plex",
            "plex",
            "Intro & Credits: the next job removes the ones this app sent",
            "Plex loses the markers this app sent, on the next job.",
        ),
        ("keeps_plex", "plex-1", "Plex", "plex", "Intro & Credits: keeps Plex's own", "Plex keeps its own markers."),
        ("keeps_emby", "emby-1", "Emby", "emby", "Intro & Credits: keeps Emby's own", "Emby keeps its own markers."),
        (
            "not_enabled",
            "plex-1",
            "Plex",
            "plex",
            "Intro & Credits is off",
            "Plex has Intro & Credits off.",
        ),
        ("nothing_to_publish", "plex-1", "Plex", "plex", "Intro & Credits: nothing to send yet", None),
        (
            "unknown",
            "plex-1",
            "Plex",
            "plex",
            "Couldn't read what this server shows",
            "Plex couldn't be read just now.",
        ),
    ]


@pytest.mark.e2e
class TestServersCard:
    """Every plan's words on the servers card and in the summary, and each row's extra lines."""

    @pytest.mark.parametrize(
        ("plan", "sid", "name", "stype", "card_words", "sentence"),
        _plan_cells(),
        ids=[c[0] for c in _plan_cells()],
    )
    def test_each_plan_reads_the_same_on_the_card_and_in_the_summary(
        self,
        authed_page: Page,
        app_url: str,
        plan: str,
        sid: str,
        name: str,
        stype: str,
        card_words: str,
        sentence: str | None,
    ) -> None:
        file, item = fx.checked_episode()
        item["servers"][0] = fx.server_row(sid, name, stype, plan=plan, current=[])
        fx.install(authed_page, fx.api_with((file, item)))
        fx.open_file(authed_page, app_url, fx.EPISODE)

        row = authed_page.locator(f"#inspServers .insp-server[data-server-id='{sid}']")
        expect(row.locator(".insp-server-plan")).to_have_text(card_words)
        said = f"{sentence} " if sentence else ""
        expect(authed_page.locator("#inspTiles [data-tile='servers'] .insp-stat-sub")).to_have_text(
            f"{said}Jellyfin gets them on the next job."
        )

    @pytest.mark.parametrize(
        ("plan", "sentence"),
        [
            ("keeps_plex", "Plex and Emby keep their own markers."),
            ("will_add", "Plex and Emby get them on the next job."),
        ],
    )
    def test_servers_in_the_same_state_share_one_sentence(
        self, authed_page: Page, app_url: str, plan: str, sentence: str
    ) -> None:
        file, item = fx.checked_episode()
        emby_plan = "keeps_emby" if plan == "keeps_plex" else plan
        item["servers"] = [
            fx.server_row("plex-1", "Plex", "plex", plan=plan, current=[]),
            fx.server_row("emby-1", "Emby", "emby", plan=emby_plan, current=[]),
        ]
        fx.install(authed_page, fx.api_with((file, item)))
        fx.open_file(authed_page, app_url, fx.EPISODE)

        expect(authed_page.locator("#inspTiles [data-tile='servers'] .insp-stat-sub")).to_have_text(sentence)

    def test_reasons_publish_messages_versions_and_file_locations(self, authed_page: Page, app_url: str) -> None:
        file, item = fx.checked_episode()
        emby_bif = f"{os.path.dirname(fx.EPISODE)}/Blood Legacy (2024) - S01E01 - [WEBDL-1080p]-320-10.bif"
        file["previews"].append(
            fx.preview_row("emby-1", "Emby", "emby", path=emby_bif, exists=True, frame_count=166, interval_ms=10_000)
        )
        item["servers"] = [
            fx.server_row(
                "plex-1",
                "Plex",
                "plex",
                plan="will_add",
                plan_reason="The file was replaced since the last job",
                publish_status="failed",
                publish_message="Plex answered HTTP 500 when the markers were sent",
                version_count=2,
            ),
            fx.server_row(
                "jf-1",
                "Jellyfin",
                "jellyfin",
                plan="will_add",
                publish_status="waiting",
                publish_message="Waiting for Jellyfin to add the file",
                version_count=2,
            ),
            fx.server_row(
                "emby-1",
                "Emby",
                "emby",
                plan="nothing_to_publish",
                publish_status="skipped",
                publish_message="Skipped: Emby shows no recaps",
            ),
            fx.server_row(
                "plex-2",
                "Plex 4K",
                "plex",
                plan="up_to_date",
                publish_status="written",
                publish_message="Sent 2 markers",
            ),
        ]
        fx.install(authed_page, fx.api_with((file, item)))
        fx.open_file(authed_page, app_url, fx.EPISODE)

        plex = authed_page.locator("#inspServers .insp-server[data-server-id='plex-1']")
        expect(plex).to_contain_text("The file was replaced since the last job")
        expect(plex).to_contain_text("Plex answered HTTP 500 when the markers were sent")
        expect(plex).to_contain_text("All versions of this item share one set of markers")

        jf = authed_page.locator("#inspServers .insp-server[data-server-id='jf-1']")
        expect(jf).to_contain_text("Waiting for Jellyfin to add the file")
        # Only Plex keeps one set of markers for every version.
        expect(jf).not_to_contain_text("All versions of this item")

        emby = authed_page.locator("#inspServers .insp-server[data-server-id='emby-1']")
        expect(emby).to_contain_text("Skipped: Emby shows no recaps")
        expect(emby).to_contain_text("Preview in place · 166 thumbnails")
        locations = authed_page.locator("#inspServers .insp-locations")
        locations.locator("summary", has_text="File locations").click()
        expect(locations.locator("div")).to_have_text(
            [
                f"Plex · Preview: {fx.PLEX_BIF}",
                f"Jellyfin · Trickplay folder: {file['previews'][1]['path']}",
                f"Emby · Preview (next to the video): {emby_bif}",
            ]
        )

        plex4k = authed_page.locator("#inspServers .insp-server[data-server-id='plex-2']")
        expect(plex4k).to_contain_text("Intro & Credits up to date · sent by this app")
        # A written publish needs no message of its own.
        expect(plex4k).not_to_contain_text("Sent 2 markers")
        expect(plex4k).not_to_contain_text("All versions of this item")
        expect(plex4k).to_contain_text("Preview: not looked up")


@pytest.mark.e2e
class TestLanesAndNotChecked:
    """Server rows in every state, and the not-checked card's variants."""

    def test_rows_say_where_each_marker_came_from(self, authed_page: Page, app_url: str) -> None:
        file, item = fx.unchecked_film()
        item["servers"] = [
            fx.server_row(
                "plex-1",
                "Plex",
                "plex",
                current=[{"type": "credits", "start_ms": 7_768_000, "end_ms": None, "ours": False, "stale": True}],
                duration_ms=fx.FILM_MS,
            ),
            fx.server_row(
                "jf-1",
                "Jellyfin",
                "jellyfin",
                current=[{"type": "intro", "start_ms": 60_000, "end_ms": 90_000, "ours": True, "stale": False}],
            ),
            fx.server_row("emby-1", "Emby", "emby", markers_enabled=False, current=[]),
            fx.server_row("jf-2", "Jellyfin Kids", "jellyfin", current=[]),
        ]
        fx.install(authed_page, fx.api_with((file, item)))
        fx.open_file(authed_page, app_url, fx.FILM)

        lanes = authed_page.locator("#inspStrip")
        expect(lanes.locator(".insp-lane[data-server-id='emby-1']")).to_have_text("Intro & Credits is off")
        expect(lanes.locator(".insp-lane[data-server-id='jf-2']")).to_have_text(
            "Nothing here yet · check this film first"
        )
        plex = lanes.locator(".insp-lane[data-server-id='plex-1'] .insp-band")
        expect(plex).to_have_text("Plex's own · Credits 2:09:28 → end (made for an earlier file)")
        expect(plex).to_have_class(re.compile(r"\bis-own\b"))
        # Jellyfin's intro was sent there by this app earlier: ours, tinted, not a server's own.
        jf = lanes.locator(".insp-lane[data-server-id='jf-1'] .insp-band")
        expect(jf).to_have_text("This app · Intro 1:00-1:30")
        expect(jf).to_have_class(re.compile(r"\bis-tint\b"))
        expect(authed_page.locator("#inspJumps button")).to_have_text(["Plex2:09:28"])
        expect(authed_page.locator("#inspServers .insp-server[data-server-id='jf-1'] .insp-server-shows")).to_have_text(
            "This app · intro 1:00-1:30"
        )
        expect(
            authed_page.locator("#inspServers .insp-server[data-server-id='plex-1'] .insp-server-shows")
        ).to_have_text("Plex's own · credits 2:09:28 → end (made for an earlier file)")

    def test_the_decided_lane_says_nothing_yet_for_a_server_that_shows_none_of_the_decided_types(
        self, authed_page: Page, app_url: str
    ) -> None:
        file, item = fx.checked_episode()
        item["servers"][1]["can_show"] = ["recap"]
        fx.install(authed_page, fx.api_with((file, item)))
        fx.open_file(authed_page, app_url, fx.EPISODE)
        expect(authed_page.locator("#inspStrip .insp-lane[data-server-id='jf-1']")).to_have_text("Nothing yet")

    @pytest.mark.parametrize(
        ("servers", "text"),
        [
            (
                [fx.server_row("plex-1", "Plex", "plex", keeps_server_markers=True, current=[])],
                "No server shows intro or credits markers for this file yet. Checking the film decides this app's markers.",
            ),
            (
                [
                    fx.server_row("plex-1", "Plex", "plex", current=[]),
                    fx.server_row("jf-1", "Jellyfin", "jellyfin", current=None, error="Couldn't reach Jellyfin"),
                ],
                "Checking the film decides this app's markers.",
            ),
            (
                [
                    fx.server_row(
                        "emby-1",
                        "Emby Den",
                        "emby",
                        keeps_server_markers=True,
                        current=[
                            {"type": "intro", "start_ms": 60_000, "end_ms": 90_000, "ours": False, "stale": False}
                        ],
                    ),
                    fx.server_row(
                        "emby-2",
                        "Emby Loft",
                        "emby",
                        keeps_server_markers=True,
                        markers_enabled=False,
                        current=[
                            {"type": "intro", "start_ms": 60_000, "end_ms": 90_000, "ours": False, "stale": False}
                        ],
                    ),
                ],
                "Emby Den shows 1 intro marker of its own today and Emby Loft shows 1 intro marker of its own today, "
                "drawn in grey on the timeline. Checking the film decides this app's markers. With “Keep Emby's” on, Emby "
                "Den keeps its own either way.",
            ),
        ],
        ids=["every-server-read-none-shown", "one-server-unread", "emby-keeps-its-own"],
    )
    def test_the_not_checked_summary(self, authed_page: Page, app_url: str, servers: list[dict], text: str) -> None:
        file, item = fx.unchecked_film()
        item["servers"] = servers
        fx.install(authed_page, fx.api_with((file, item)))
        fx.open_file(authed_page, app_url, fx.FILM)
        expect(authed_page.locator("#inspNotChecked .insp-notchecked-text")).to_have_text(text)


@pytest.mark.e2e
class TestEvidenceNotes:
    """Agreement at the 5 s (intro) and 10 s (credits) edges, an unused answer, and the empty card."""

    def test_answers_agree_up_to_the_tolerance_and_not_past_it(self, authed_page: Page, app_url: str) -> None:
        file, item = fx.checked_episode()
        item["evidence"] = [
            fx.evidence_row("season_audio", "intro", 165_000, 179_000, label="20/20"),
            fx.evidence_row("chapters", "intro", 170_000, 184_000),
            fx.evidence_row("theintrodb", "intro", 171_000, 185_000),
            fx.evidence_row("introdb", "intro", 165_000, 209_000),
            fx.evidence_row("skipdb", "intro", 171_000, 179_000),
            fx.evidence_row("chapters", "credits", 1_499_000, None, label="Credits"),
            fx.evidence_row("credits_text", "credits", 1_502_000, None),
            fx.evidence_row("skipdb", "credits", 1_509_000, None),
            fx.evidence_row("introdb", "credits", 1_510_000, None),
        ]
        fx.install(authed_page, fx.api_with((file, item)))
        fx.open_file(authed_page, app_url, fx.EPISODE)

        evidence = authed_page.locator("#inspEvidence")
        cells = [
            (
                evidence.locator(".insp-ev[data-source='chapters']", has_text="Intro 2:50-3:04"),
                "Agrees with the season audio, so that answer is kept",
                "bi-check-lg",
            ),
            (
                evidence.locator(".insp-ev[data-source='theintrodb']"),
                "6 s from the decision, so not used",
                "bi-exclamation-triangle",
            ),
            (
                evidence.locator(".insp-ev[data-source='introdb']", has_text="Intro 2:45-3:29"),
                "30 s from the decision, so not used",
                "bi-exclamation-triangle",
            ),
            (
                evidence.locator(".insp-ev[data-source='skipdb']", has_text="Intro 2:51-2:59"),
                "Agrees with the season audio, so that answer is kept",
                "bi-check-lg",
            ),
            (
                evidence.locator(".insp-ev[data-source='skipdb']", has_text="Credits at"),
                "Agrees with the chapters and the credit text, so those answers are kept",
                "bi-check-lg",
            ),
            (
                evidence.locator(".insp-ev[data-source='introdb']", has_text="Credits at"),
                "11 s from the decision, so not used",
                "bi-exclamation-triangle",
            ),
        ]
        for row, note, icon in cells:
            expect(row.locator(":scope > div").nth(2).locator(".insp-small")).to_have_text(note)
            expect(row.locator(".insp-ev-icon i")).to_have_class(f"bi {icon}")

    def test_a_marker_kept_from_a_replaced_file_shows_no_stored_key(self, authed_page: Page, app_url: str) -> None:
        file, item = fx.checked_episode()
        for decision in item["decisions"].values():
            for found in decision.get("markers") or []:
                found["decided_by"] = ["carried_over"]
        item["evidence"] = [fx.evidence_row("chapters", "intro", 165_000, 179_000)]
        fx.install(authed_page, fx.api_with((file, item)))
        fx.open_file(authed_page, app_url, fx.EPISODE)

        note = authed_page.locator("#inspEvidence .insp-ev[data-source='chapters'] .insp-ev-note")
        expect(note).to_have_text("Agrees with the file it replaced, so that answer is kept")
        expect(authed_page.get_by_text("From Replaced file").first).to_be_visible()
        expect(authed_page.locator("body")).not_to_contain_text("carried_over")

    def test_an_answer_for_a_type_nothing_was_found_for_says_not_used(self, authed_page: Page, app_url: str) -> None:
        fx.install(authed_page)
        fx.open_file(authed_page, app_url, fx.UNDECIDED)
        row = authed_page.locator("#inspEvidence .insp-ev[data-source='credits_text']")
        expect(row.locator(":scope > div").nth(2).locator(".insp-small")).to_have_text("Not used")

    def test_an_answer_set_aside_says_the_reason_the_check_gave(self, authed_page: Page, app_url: str) -> None:
        file, item = fx.checked_episode()
        why = "it times the intro on a release with more or less before it"
        verdict = {"kind": "set_aside", "why": why}
        item["evidence"] = [fx.evidence_row("introdb", "intro", 171_000, 209_000, verdict=verdict)]
        fx.install(authed_page, fx.api_with((file, item)))
        fx.open_file(authed_page, app_url, fx.EPISODE)

        row = authed_page.locator("#inspEvidence .insp-ev[data-source='introdb']")
        expect(row.locator(".insp-ev-note")).to_have_text(f"Not used: {why}")
        expect(row.locator(".insp-ev-icon i")).to_have_class("bi bi-dash-lg")

    def test_an_empty_card_says_why(self, authed_page: Page, app_url: str) -> None:
        file, item = fx.checked_episode()
        item["evidence"] = []
        fx.install(authed_page, fx.api_with((file, item)))
        fx.open_file(authed_page, app_url, fx.EPISODE)
        expect(authed_page.locator("#inspEvidence .insp-empty-note")).to_have_text("No source answered for this file.")

    def test_an_unchecked_file_has_the_not_checked_card_instead(self, authed_page: Page, app_url: str) -> None:
        file, item = fx.unchecked_film()
        fx.install(authed_page, fx.api_with((file, item)))
        fx.open_file(authed_page, app_url, fx.FILM)
        expect(authed_page.locator("#inspNotChecked")).to_be_visible()
        expect(authed_page.locator("#inspEvidence")).to_have_count(0)


@pytest.mark.e2e
class TestSearchEdges:
    """Nothing found, a failed search, the scope, row states, a show's read error, and the address bar."""

    def test_nothing_found(self, authed_page: Page, app_url: str) -> None:
        fx.install(authed_page)
        authed_page.goto(f"{app_url}/inspector")
        authed_page.locator("#inspQuery").fill("zzz")
        expect(authed_page.locator("#inspResults")).to_have_text("Nothing found for “zzz”.")

    @pytest.mark.parametrize(
        ("body", "text"),
        [
            ({"error": "Plex timed out"}, "Couldn't search: Plex timed out"),
            ({}, "Couldn't search: HTTP 502"),
        ],
        ids=["with-error", "without-error"],
    )
    def test_a_failed_search_says_why(self, authed_page: Page, app_url: str, body: dict, text: str) -> None:
        api = fx.install(authed_page)
        api.answers["search"] = (502, body)
        authed_page.goto(f"{app_url}/inspector")
        authed_page.locator("#inspQuery").fill("matrix")
        expect(authed_page.locator("#inspResults .text-danger")).to_have_text(text)

    def test_the_scope_searches_one_server(self, authed_page: Page, app_url: str) -> None:
        api = fx.install(authed_page)
        api.servers_list.append({"id": "emby-off", "name": "Emby", "type": "emby", "enabled": False})
        authed_page.goto(f"{app_url}/inspector")
        # A disabled server isn't offered.
        expect(authed_page.locator("#inspScope option")).to_have_text(["All servers", "Plex", "Jellyfin"])
        authed_page.locator("#inspQuery").fill("matrix")
        expect(authed_page.locator("#inspResults button.insp-row")).to_have_count(3)
        with authed_page.expect_response(lambda r: "/api/media/search?" in r.url):
            authed_page.locator("#inspScope").select_option("jf-1")
        assert api.search_requests == [{"q": "matrix"}, {"q": "matrix", "server_id": "jf-1"}]

    def test_a_phone_clip_is_a_video_with_its_folder(self, authed_page: Page, app_url: str) -> None:
        api = fx.install(authed_page)
        clip = {
            "kind": "clip",
            "title": "IMG_0001",
            "year": 2024,
            "paths": ["/data/Photos/Mum/IMG_0001.MOV"],
            "servers": [{"id": "plex-1", "name": "Plex", "type": "plex"}],
        }
        api.answers["search"] = (200, {"query": "IMG_0001", "results": [clip], "error": None})
        authed_page.goto(f"{app_url}/inspector")
        authed_page.locator("#inspQuery").fill("IMG_0001")
        expect(authed_page.locator("#inspResults .insp-row-meta")).to_have_text("Video · Mum · Plex")

    def test_rows_say_when_a_status_couldnt_be_checked_or_isnt_in_a_library(
        self, authed_page: Page, app_url: str
    ) -> None:
        api = fx.install(authed_page)
        api.status_items = {
            fx.FILM: {"in_library": True, "error": "Plex timed out"},
            fx.search_results()[2]["paths"][0]: {"in_library": False},
        }
        authed_page.goto(f"{app_url}/inspector")
        authed_page.locator("#inspQuery").fill("matrix")
        rows = authed_page.locator("#inspResults button.insp-row")
        expect(rows.nth(0).locator(".insp-cell-preview")).to_have_text("Couldn't check")
        expect(rows.nth(0).locator(".insp-cell-markers")).to_have_text("—")
        expect(rows.nth(1).locator(".insp-cell-preview")).to_have_text("Not in a library")
        expect(rows.nth(1).locator(".insp-cell-markers")).to_have_text("—")
        expect(rows.nth(2).locator(".insp-cell-markers")).to_have_text("Nothing found")

    def test_a_failed_status_read_marks_every_row(self, authed_page: Page, app_url: str) -> None:
        api = fx.install(authed_page)
        api.answers["status"] = (500, {"error": "Plex timed out"})
        authed_page.goto(f"{app_url}/inspector")
        authed_page.locator("#inspQuery").fill("matrix")
        expect(authed_page.locator("#inspResults button.insp-row .insp-cell-preview")).to_have_text(
            ["Couldn't check"] * 3
        )

    def test_a_show_that_cant_be_read_says_why(self, authed_page: Page, app_url: str) -> None:
        api = fx.install(authed_page)
        api.answers["show"] = (500, {"error": "Permission denied reading the show's folder"})
        authed_page.goto(f"{app_url}/inspector")
        authed_page.locator("#inspQuery").fill("blood")
        authed_page.locator("#inspResults button.insp-row").first.click()
        expect(authed_page.locator(".insp-show")).to_have_text(
            "Couldn't read this show's episodes: Permission denied reading the show's folder"
        )

    def test_fewer_than_two_characters_hide_the_results(self, authed_page: Page, app_url: str) -> None:
        fx.install(authed_page)
        authed_page.goto(f"{app_url}/inspector")
        authed_page.locator("#inspQuery").fill("matrix")
        expect(authed_page.locator("#inspResults button.insp-row")).to_have_count(3)
        authed_page.locator("#inspQuery").fill("m")
        expect(authed_page.locator("#inspResults")).to_be_hidden()

    def test_a_q_in_the_address_runs_that_search(self, authed_page: Page, app_url: str) -> None:
        api = fx.install(authed_page)
        authed_page.goto(f"{app_url}/inspector?q=matrix")
        expect(authed_page.locator("#inspQuery")).to_have_value("matrix")
        expect(authed_page.locator("#inspResults button.insp-row")).to_have_count(3)
        assert api.search_requests == [{"q": "matrix"}]

    def test_browser_back_returns_to_the_search_and_forward_reopens_the_file(
        self, authed_page: Page, app_url: str
    ) -> None:
        fx.install(authed_page)
        authed_page.goto(f"{app_url}/inspector")
        authed_page.locator("#inspQuery").fill("matrix")
        authed_page.locator("#inspResults button.insp-row").first.click()
        expect(authed_page.locator("#inspTitle")).to_have_text("The Matrix")

        authed_page.go_back()
        expect(authed_page.locator("#inspSearch")).to_be_visible()
        expect(authed_page.locator("#inspFile")).to_be_hidden()
        expect(authed_page.locator("#inspResults button.insp-row")).to_have_count(3)
        assert urlparse(authed_page.url).query == ""

        authed_page.go_forward()
        expect(authed_page.locator("#inspTitle")).to_have_text("The Matrix")
        expect(authed_page.locator("#inspSearch")).to_be_hidden()


@pytest.mark.e2e
class TestPreviewOnly:
    """``?bif=`` shows a preview file on its own, with no actions and no Intro & Credits read."""

    def test_a_bif_opens_its_frames_and_nothing_else(self, authed_page: Page, app_url: str) -> None:
        api = fx.install(authed_page)
        api.bif_info[fx.PLEX_BIF] = {
            "path": fx.PLEX_BIF,
            "version": 0,
            "frame_count": 40,
            "frame_interval_ms": 2000,
            "file_size": 400_000,
            "created_at": "2026-09-27T14:19:00+00:00",
        }
        authed_page.goto(f"{app_url}/inspector?bif={quote(fx.PLEX_BIF)}")
        expect(authed_page.locator("#inspLoading")).to_have_count(0, timeout=10_000)

        expect(authed_page.locator("#inspTitle")).to_have_text("index-sd.bif")
        expect(authed_page.locator("#inspPath")).to_have_text(fx.PLEX_BIF)
        expect(authed_page.locator("#inspChips")).to_have_text("Preview file")
        expect(authed_page.locator("#inspTiles .insp-stat")).to_have_count(1)
        expect(authed_page.locator("#inspTiles [data-tile='preview'] .insp-stat-title")).to_have_text(
            "40 thumbnails · every 2 s"
        )
        expect(authed_page.locator("#inspNow")).to_have_text("0:00")
        expect(authed_page.locator("#inspFrameText")).to_have_text("thumbnail 1 of 40 · one every 2 s")
        expect(authed_page.locator("#inspNowTag")).to_have_text("")
        # No rows, no chips: a bare preview file has nothing of Intro & Credits to show.
        expect(authed_page.locator("#inspStrip .insp-lane")).to_have_count(0)
        expect(authed_page.locator("#inspJumps button")).to_have_count(0)
        expect(authed_page.locator(".insp-actions")).to_have_count(0)
        authed_page.locator("#inspStrip .insp-tl-frame[data-index='3'] .insp-tl-img").click()
        expect(authed_page.locator("#inspBigTime")).to_have_text("0:06")
        expect(authed_page.locator("#inspBigText")).to_have_text("thumbnail 4 of 40")
        fx.screenshot(authed_page, "22-bif-only")
        assert api.item_requests == []
        assert api.file_requests == []

    def test_a_bif_that_cant_be_read_says_so(self, authed_page: Page, app_url: str) -> None:
        api = fx.install(authed_page)
        authed_page.goto(f"{app_url}/inspector?bif={quote('/plex/elsewhere/index-sd.bif')}")
        expect(authed_page.locator('[data-state="Couldn\'t open this file"]')).to_contain_text("Not a preview file")
        expect(authed_page.locator(".insp-actions")).to_have_count(0)
        assert api.item_requests == []


@pytest.mark.e2e
class TestTooltipsAndFrames:
    """Info icons on every header action, toggle and the timeline, and tooltips disposed on re-render."""

    def test_every_header_action_and_toggle_has_an_info_icon(self, authed_page: Page, app_url: str) -> None:
        fx.install(authed_page)
        fx.open_file(authed_page, app_url, fx.EPISODE)
        actions = authed_page.locator(".insp-actions > span")
        expect(actions.locator("button:not(.info-icon)")).to_have_text(
            ["Regenerate preview", "Re-detect Intro & Credits", "Lock", "Adjust"]
        )
        labels = [actions.nth(i).locator(".info-icon").get_attribute("aria-label") or "" for i in range(4)]
        words = ("preview", "every source", "Keep these times", "one second at a time")
        for label, word in zip(labels, words, strict=True):
            assert word in label
        toggles = authed_page.locator("span:has(> .insp-seg) > .info-icon")
        expect(toggles).to_have_count(1)
        expect(toggles).to_have_attribute("aria-label", re.compile(r"^Click an episode to open it"))
        expect(authed_page.locator("#inspTimeline .insp-tl-title .info-icon")).to_have_attribute(
            "aria-label", re.compile(r"Each row below shows what that server gives viewers\.$")
        )

    def test_a_tooltip_open_during_a_re_render_is_removed(self, authed_page: Page, app_url: str) -> None:
        fx.install(authed_page)
        fx.open_file(authed_page, app_url, fx.EPISODE)
        authed_page.locator("#inspTimeline .insp-tl-title .info-icon").hover()
        tooltip = authed_page.locator(".tooltip")
        expect(tooltip).to_have_count(1)
        expect(tooltip).to_contain_text("Every thumbnail in the preview, in order")
        shown = tooltip.get_attribute("id")
        assert shown
        # A click that doesn't move the mouse re-renders the page; the tooltip open on it must go with it.
        authed_page.locator("#inspLock").dispatch_event("click")
        expect(authed_page.locator("#inspLockConfirmRow")).to_be_visible()
        expect(authed_page.locator(f"#{shown}")).to_have_count(0)
        authed_page.mouse.move(0, 0)
        expect(tooltip).to_have_count(0)


@pytest.mark.e2e
class TestAdjustFrames:
    """Adjust's frame reads, failing and asked again."""

    def test_a_failing_frame_read_says_why(self, authed_page: Page, app_url: str) -> None:
        file, item = fx.checked_episode()
        api = fx.api_with((_no_preview(file), item))
        api.frames_error = (500, {"error": "ffmpeg couldn't seek in this file"})
        fx.install(authed_page, api)
        fx.open_file(authed_page, app_url, fx.EPISODE)
        authed_page.locator("#inspAdjust").click()
        expect(authed_page.locator("[data-edge='intro-start'] .insp-frames")).to_have_text(
            "Couldn't read frames here: ffmpeg couldn't seek in this file"
        )

    def test_a_busy_frame_read_is_asked_again(self, authed_page: Page, app_url: str) -> None:
        file, item = fx.checked_episode()
        api = fx.api_with((_no_preview(file), item))
        api.frames_busy = {162_000: 1}
        fx.install(authed_page, api)
        fx.open_file(authed_page, app_url, fx.EPISODE)
        authed_page.locator("#inspAdjust").click()
        first = authed_page.locator("[data-edge='intro-start'] .insp-frames")
        expect(first.locator(".insp-frame img")).to_have_count(8)
        expect(first).not_to_contain_text("Couldn't read frames")
        asks = [r for r in api.frame_requests if r["start_ms"] == 162_000]
        assert asks == [{"path": fx.EPISODE, "start_ms": 162_000, "count": 8}] * 2

    def test_nudging_on_reads_only_the_frames_still_shown(self, authed_page: Page, app_url: str) -> None:
        file, item = fx.checked_episode()
        api = fx.api_with((_no_preview(file), item))
        fx.install(authed_page, api)
        held: list[Route] = []
        asked: list[int] = []

        def frames(route: Route) -> None:
            asked.append(int(parse_qs(urlparse(route.request.url).query)["start_ms"][0]))
            if len(asked) <= 2:
                held.append(route)
            else:
                route.fallback()

        authed_page.route("**/api/inspector/frames**", frames)
        fx.open_file(authed_page, app_url, fx.EPISODE)
        authed_page.locator("#inspAdjust").click()
        wait_until(authed_page, lambda: len(held) == 2)
        later = authed_page.locator("[data-edge='intro-start']").get_by_role(
            "button", name="Move the intro start one second later"
        )
        for _ in range(3):
            later.click()
        expect(authed_page.locator("[data-edge='intro-start'] input")).to_have_value("2:48")
        first_two = list(asked)

        for route in held:
            route.fallback()

        start_strip = authed_page.locator("[data-edge='intro-start'] .insp-frames")
        expect(start_strip.locator(".insp-frame img")).to_have_count(8)
        # The strips of 2:46 and 2:47 were left behind before their turn came.
        assert asked[:2] == first_two
        assert 165_000 in asked and not {163_000, 164_000} & set(asked), asked

        # A dropped read is asked afresh when its strip comes back.
        authed_page.locator("[data-edge='intro-start']").get_by_role(
            "button", name="Move the intro start one second earlier"
        ).click()
        expect(start_strip.locator(".insp-frame img")).to_have_count(8)
        assert asked.count(164_000) == 1, asked


@pytest.mark.e2e
class TestKeyboardFocus:
    """A redraw of the Inspector leaves the keyboard where it was."""

    def test_two_nudges_by_keyboard(self, authed_page: Page, app_url: str) -> None:
        fx.install(authed_page)
        fx.open_file(authed_page, app_url, fx.EPISODE)
        authed_page.locator("#inspAdjust").click()
        later = authed_page.locator("[data-edge='intro-start']").get_by_role(
            "button", name="Move the intro start one second later"
        )
        later.focus()

        authed_page.keyboard.press("Enter")
        authed_page.keyboard.press("Enter")

        expect(authed_page.locator("[data-edge='intro-start'] input")).to_have_value("2:47")
        expect(later).to_be_focused()

    def test_tab_from_a_changed_time_reaches_the_next_control(self, authed_page: Page, app_url: str) -> None:
        fx.install(authed_page)
        fx.open_file(authed_page, app_url, fx.EPISODE)
        authed_page.locator("#inspAdjust").click()
        field = authed_page.locator("[data-edge='intro-start'] input")
        field.fill("2:50")

        authed_page.keyboard.press("Tab")

        expect(authed_page.locator("[data-adjust='intro'] .insp-adjust-range")).to_have_text("2:50 → 2:59")
        focused = authed_page.evaluate(
            "() => [document.activeElement.tagName, document.activeElement.closest('#inspAdjustPanel') !== null]"
        )
        assert focused[0] != "BODY" and focused[1], focused
        expect(field).not_to_be_focused()

    def test_a_result_row_keeps_focus_when_its_status_arrives(self, authed_page: Page, app_url: str) -> None:
        api = fx.install(authed_page)
        api.hold_writes = {"status"}
        authed_page.goto(f"{app_url}/inspector")
        authed_page.locator("#inspQuery").fill("matrix")
        row = authed_page.locator("#inspResults button.insp-row").first
        row.focus()
        wait_until(authed_page, lambda: api.held_writes)

        api.release_writes()

        expect(row.locator(".insp-cell-preview")).to_have_text("Ready · 4,089 thumbnails")
        expect(row).to_be_focused()


@pytest.mark.e2e
class TestSeasonExtras:
    """The season view: read only when chosen, its error, its dots and a refused publish."""

    def test_the_season_is_read_only_when_chosen_and_its_dots_are_labelled(
        self, authed_page: Page, app_url: str
    ) -> None:
        api = fx.install(authed_page)
        fx.open_file(authed_page, app_url, fx.EPISODE)
        expect(authed_page.locator("#inspTiles")).to_be_visible()
        assert api.season_requests == []

        authed_page.locator("#inspScopeSeason").click()
        dots = authed_page.locator("#inspSeason button.insp-season-row").nth(0).locator(".insp-dot")
        expect(dots).to_have_count(2)
        assert api.season_requests == [fx.EPISODE]
        for i, title in enumerate(("Plex: shows this app's markers", "Jellyfin: Waiting for Jellyfin to add the file")):
            expect(dots.nth(i)).to_have_attribute("title", title)
            expect(dots.nth(i)).to_have_attribute("aria-label", title)
            expect(dots.nth(i)).to_have_attribute("role", "img")

    def test_a_season_that_cant_be_read_says_why(self, authed_page: Page, app_url: str) -> None:
        api = fx.install(authed_page)
        api.answers["season"] = (500, {"error": "Couldn't list the season folder"})
        fx.open_file(authed_page, app_url, fx.EPISODE, view="season")
        season = authed_page.locator("#inspSeason")
        expect(season.locator(".insp-message-title")).to_have_text("Couldn't read this season")
        expect(season.locator(".insp-small")).to_have_text("Couldn't list the season folder")

    def test_a_refused_publish_says_why(self, authed_page: Page, app_url: str) -> None:
        api = fx.install(authed_page)
        api.answers["publish"] = (409, {"error": "A season job is already queued"})
        fx.open_file(authed_page, app_url, fx.EPISODE, view="season")
        publish = authed_page.locator("#inspPublishSeason")
        with authed_page.expect_response(lambda r: r.url.endswith("/api/markers/season/publish")):
            publish.click()
        expect(authed_page.locator("#toastTitle")).to_have_text("Couldn't publish the season")
        expect(authed_page.locator("#toastBody")).to_have_text("A season job is already queued")
        expect(publish).to_have_text("Publish 9 to 2 servers")
        expect(publish).to_be_enabled()
        expect(authed_page.locator("#inspJobBanner")).to_be_hidden()
        assert api.season_publishes == [{"path": fx.EPISODE}]


_LARGE_JOB = {
    "id": "large-audio",
    "kind": "loudness",
    "status": "pending",
    "library_name": "Whole library",
    "config": {"file_paths": [], "file_paths_ref": "input.json", "file_paths_count": 1001},
}


def _emit_large_job_start_and_updates(page: Page) -> None:
    for _ in range(10):
        _emit(page, "job_updated", _LARGE_JOB)
    _emit(page, "job_started", _LARGE_JOB)
    fx.let_debounce_pass(page)


@pytest.mark.e2e
def test_a_large_job_holding_this_file_shows_the_banner_until_it_ends(authed_page, app_url):
    file, item = fx.checked_episode()
    api = fx.api_with((file, item))
    TestJobsSocket._open_with_socket(authed_page, app_url, api)
    authed_page.clock.install()
    api.files[fx.EPISODE]["job"] = {
        "id": "large-audio",
        "kind": "loudness",
        "status": "pending",
        "name": "Whole library",
        "percent": 0,
    }
    _emit(authed_page, "job_created", _LARGE_JOB)
    fx.let_debounce_pass(authed_page)
    expect(authed_page.locator("#inspJobBanner")).to_contain_text("Whole library")
    _emit_large_job_start_and_updates(authed_page)
    assert api.item_requests == [fx.EPISODE, fx.EPISODE]

    api.files[fx.EPISODE]["job"] = None
    _emit(authed_page, "job_completed", {**_LARGE_JOB, "status": "completed"})
    fx.let_debounce_pass(authed_page)
    expect(authed_page.locator("#inspJobBanner")).to_be_hidden()
    assert api.item_requests == [fx.EPISODE] * 3


@pytest.mark.e2e
def test_a_large_job_without_this_file_reads_it_once_when_it_starts_and_once_when_it_ends(authed_page, app_url):
    file, item = fx.checked_episode()
    api = fx.api_with((file, item))
    TestJobsSocket._open_with_socket(authed_page, app_url, api)
    authed_page.clock.install()
    _emit(authed_page, "job_created", _LARGE_JOB)
    fx.let_debounce_pass(authed_page)
    assert api.item_requests == [fx.EPISODE] * 2
    _emit_large_job_start_and_updates(authed_page)
    assert api.item_requests == [fx.EPISODE] * 2

    _emit(authed_page, "job_completed", {**_LARGE_JOB, "status": "completed"})
    fx.let_debounce_pass(authed_page)
    assert api.item_requests == [fx.EPISODE] * 3
    expect(authed_page.locator("#inspJobBanner")).to_be_hidden()
