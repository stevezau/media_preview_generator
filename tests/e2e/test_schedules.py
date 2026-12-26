"""E2E tests for the Schedules UI on /automation.

/api/schedules and the server list are mocked: these check what the page shows and the body it sends, not what the
server does with it.
"""

from __future__ import annotations

import re

import pytest
from playwright.sync_api import Page, Route, expect

from ._helpers import (
    _capture_schedule_writes,
    _open_new_schedule,
    _save_schedule,
    _seed_servers_for_schedule_modal,
    expect_modal_shown,
    settle,
    wait_until,
    watch_modal_shown,
)
from ._mocks import _fulfill_json, mock_servers_list
from .conftest import accept_app_confirm


def _tick_library(page: Page, server_id: str) -> None:
    """Untick All Libraries (which enables the rows), then tick that server's library."""
    expect(page.locator(f'.schedule-library-checkbox[data-server-id="{server_id}"]')).to_be_attached(timeout=3000)
    page.locator("#scheduleLibraryAll").uncheck()
    page.locator(f'.schedule-library-checkbox[data-server-id="{server_id}"]').check()


@pytest.mark.e2e
class TestScheduleNonPlex:
    """With no server dropdown, the schedule's server is taken from the ticked library."""

    def test_a_ticked_jellyfin_library_pins_a_recently_added_schedule_to_it(
        self, authed_page: Page, app_url: str
    ) -> None:
        _seed_servers_for_schedule_modal(authed_page)
        captured = _capture_schedule_writes(authed_page, [])
        _open_new_schedule(authed_page, app_url)
        authed_page.locator("#scheduleName").fill("Recent JF")
        authed_page.locator("#scheduleFilesRecent").check()
        _tick_library(authed_page, "jf-1")

        _save_schedule(authed_page, "/api/schedules")

        ((method, body),) = captured
        assert method == "POST"
        assert body["server_id"] == "jf-1", body
        assert body["config"] == {
            "job_kinds": ["previews"],
            "job_type": "recently_added",
            "lookback_hours": 1,
            "libraries": [{"server_id": "jf-1", "library_id": "lib-1"}],
        }, body

    def test_a_ticked_emby_library_pins_a_whole_library_schedule_to_it(self, authed_page: Page, app_url: str) -> None:
        _seed_servers_for_schedule_modal(authed_page)
        captured = _capture_schedule_writes(authed_page, [])
        _open_new_schedule(authed_page, app_url)
        authed_page.locator("#scheduleName").fill("Nightly Emby")
        _tick_library(authed_page, "emby-1")

        _save_schedule(authed_page, "/api/schedules")

        ((method, body),) = captured
        assert method == "POST"
        assert body["server_id"] == "emby-1", body
        config = body["config"]
        assert config["job_kinds"] == ["previews"], body
        assert config["job_type"] == "full_library", body
        assert config["sort_by"] == "default", body


@pytest.mark.e2e
@pytest.mark.parametrize(
    ("config", "expected_order"),
    [
        ({}, "inherit"),
        ({"sort_by": None}, "default"),
        ({"sort_by": ""}, "default"),
        ({"sort_by": "default"}, "default"),
        ({"sort_by": "newest"}, "newest"),
        ({"sort_by": "oldest"}, "oldest"),
        ({"sort_by": "random"}, "random"),
    ],
)
def test_edit_schedule_preserves_processing_order(
    authed_page: Page, app_url: str, config: dict, expected_order: str
) -> None:
    """Older schedules with no override keep inheriting the configured order."""
    _seed_servers_for_schedule_modal(authed_page)
    authed_page.route(
        "**/api/schedules",
        lambda route: _fulfill_json(
            route,
            {
                "schedules": [
                    {
                        "id": "order",
                        "name": "Order",
                        "config": {"job_kinds": ["previews"], "job_type": "full_library", **config},
                        "cron_expression": "0 3 * * *",
                    }
                ]
            },
        ),
    )
    authed_page.goto(f"{app_url}/automation#schedules")
    authed_page.wait_for_function("schedules.some(s => s.id === 'order')")
    authed_page.evaluate("showEditScheduleModal('order')")
    expect(authed_page.locator("#scheduleSortBy")).to_have_value(expected_order)
    authed_page.route("**/api/schedules/order", lambda route: _fulfill_json(route, {"id": "order"}))
    with authed_page.expect_request("**/api/schedules/order") as saved:
        authed_page.locator("#scheduleSubmitBtn").click()
    saved_config = saved.value.post_data_json["config"]
    if expected_order == "inherit":
        assert "sort_by" not in saved_config
    else:
        assert saved_config["sort_by"] == expected_order


@pytest.mark.e2e
class TestScheduleLibrariesReuseStartJobPicker:
    def test_libraries_are_listed_under_their_server(self, authed_page: Page, app_url: str) -> None:
        _seed_servers_for_schedule_modal(authed_page)
        _open_new_schedule(authed_page, app_url)

        expect(authed_page.locator("#scheduleLibraryList .ov-lg")).to_have_count(3, timeout=3000)
        expect(authed_page.locator("#scheduleLibraryList")).to_contain_text("Home Jellyfin")
        expect(authed_page.locator("#scheduleScopeBadge")).to_contain_text("all servers")

    def test_scope_badge_names_the_server_when_every_tick_is_on_one(self, authed_page: Page, app_url: str) -> None:
        _seed_servers_for_schedule_modal(authed_page)
        _open_new_schedule(authed_page, app_url)
        _tick_library(authed_page, "emby-1")

        expect(authed_page.locator("#scheduleScopeBadge")).to_contain_text("Home Emby")
        authed_page.locator('.schedule-library-checkbox[data-server-id="jf-1"]').check()
        expect(authed_page.locator("#scheduleScopeBadge")).to_contain_text("2 servers")

    def test_unticking_every_library_blocks_the_save_with_an_inline_error(
        self, authed_page: Page, app_url: str
    ) -> None:
        _seed_servers_for_schedule_modal(authed_page)
        captured = _capture_schedule_writes(authed_page, [])
        _open_new_schedule(authed_page, app_url)
        authed_page.locator("#scheduleName").fill("No libs")
        expect(authed_page.locator('.schedule-library-checkbox[data-server-id="jf-1"]')).to_be_attached(timeout=3000)
        authed_page.locator("#scheduleLibraryAll").uncheck()

        authed_page.locator("#scheduleSubmitBtn").click()

        expect(authed_page.locator("#scheduleLibrariesError")).to_be_visible()
        assert captured == []


_INTRO_SCHEDULE = {
    "id": "sch-ic",
    "name": "Weekly Intro & Credits",
    "enabled": True,
    "trigger_type": "cron",
    "trigger_value": "0 3 * * 6",
    "library_id": None,
    "library_ids": [],
    "library_name": "All Libraries",
    "server_id": None,
    "priority": None,
    "stop_time": "",
    # What normalize_schedule_config makes of a legacy {"job_type": "intro_credits"} schedule.
    "config": {"job_kinds": ["intro_credits"], "job_type": "full_library"},
    "next_run": None,
}

_ALL_KINDS = ["previews", "intro_credits", "loudness"]


@pytest.mark.e2e
class TestScheduleMultiKind:
    def test_dialog_starts_on_previews_whole_library_with_default_priority(
        self, authed_page: Page, app_url: str
    ) -> None:
        _seed_servers_for_schedule_modal(authed_page)
        _open_new_schedule(authed_page, app_url)

        expect(authed_page.locator("#scheduleKindPreviews")).to_be_checked()
        expect(authed_page.locator("#scheduleKindMarkers")).not_to_be_checked()
        expect(authed_page.locator("#scheduleKindLoudness")).not_to_be_checked()
        expect(authed_page.locator("#scheduleFilesAll")).to_be_checked()
        expect(authed_page.locator("#scheduleLookbackGroup")).to_be_hidden()
        expect(authed_page.locator("#schedulePriority")).to_have_value("")
        hint = authed_page.locator("#schedulePriorityDefaultHint")
        expect(hint).to_be_visible()
        expect(hint).to_have_text(
            "Default: in a Recently added schedule previews use Incoming job priority (Settings). "
            "In a Whole library schedule they run at Normal. Other job types run at Low."
        )
        expect(authed_page.locator("#scheduleSummary")).to_contain_text("Whole library")
        # Info icons on the new controls use the app's tooltip pattern.
        for selector in ("#scheduleKindMarkersInfo", "#scheduleKindLoudnessInfo"):
            expect(authed_page.locator(selector)).to_have_attribute("data-bs-toggle", "tooltip")

    def test_ticking_all_three_kinds_saves_them_in_canonical_order_with_one_priority(
        self, authed_page: Page, app_url: str
    ) -> None:
        _seed_servers_for_schedule_modal(authed_page)
        captured = _capture_schedule_writes(authed_page, [])
        _open_new_schedule(authed_page, app_url)
        authed_page.locator("#scheduleName").fill("Nightly: everything")
        authed_page.locator("#scheduleKindLoudness").check()
        authed_page.locator("#scheduleKindMarkers").check()
        authed_page.locator("#schedulePriority").evaluate(
            "el => { el.value = '1'; el.dispatchEvent(new Event('change', {bubbles: true})); }"
        )

        expect(authed_page.locator("#scheduleSummary .ov-task")).to_have_count(3)
        expect(authed_page.locator("#scheduleSortByGroup")).to_be_visible()
        _save_schedule(authed_page, "/api/schedules")

        assert [method for method, _ in captured] == ["POST"]
        body = captured[0][1]
        assert body["config"] == {
            "job_kinds": _ALL_KINDS,
            "job_type": "full_library",
            "sort_by": "default",
            "added_filter": "all",
        }
        assert body["priority"] == 1
        assert (body["library_ids"], body["server_id"]) == ([], "")
        assert "libraries" not in body["config"]

    def test_intro_credits_alone_hides_the_order_keeps_the_filters_and_saves_no_sort(
        self, authed_page: Page, app_url: str
    ) -> None:
        _seed_servers_for_schedule_modal(authed_page)
        captured = _capture_schedule_writes(authed_page, [])
        _open_new_schedule(authed_page, app_url)
        authed_page.locator("#scheduleName").fill("Markers nightly")
        authed_page.locator("#scheduleKindMarkers").check()
        authed_page.locator("#scheduleKindPreviews").uncheck()

        expect(authed_page.locator("#scheduleSortByGroup")).to_be_hidden()
        expect(authed_page.locator("#scheduleScanFilters")).to_be_visible()
        _save_schedule(authed_page, "/api/schedules")

        assert captured[0][1]["config"] == {
            "job_kinds": ["intro_credits"],
            "job_type": "full_library",
            "added_filter": "all",
        }

    def test_a_loudness_only_schedule_shows_and_saves_the_order(self, authed_page: Page, app_url: str) -> None:
        _seed_servers_for_schedule_modal(authed_page)
        captured = _capture_schedule_writes(authed_page, [])
        _open_new_schedule(authed_page, app_url)
        authed_page.locator("#scheduleName").fill("Loudness nightly")
        authed_page.locator("#scheduleKindLoudness").check()
        authed_page.locator("#scheduleKindPreviews").uncheck()

        expect(authed_page.locator("#scheduleSortByGroup")).to_be_visible()
        authed_page.locator("#scheduleSortBy").select_option("random")
        _save_schedule(authed_page, "/api/schedules")

        assert captured[0][1]["config"] == {
            "job_kinds": ["loudness"],
            "job_type": "full_library",
            "sort_by": "random",
            "added_filter": "all",
        }

    def test_the_last_ticked_kind_cannot_be_unticked(self, authed_page: Page, app_url: str) -> None:
        _seed_servers_for_schedule_modal(authed_page)
        _open_new_schedule(authed_page, app_url)

        authed_page.locator("#scheduleKindPreviews").click()

        expect(authed_page.locator("#scheduleKindPreviews")).to_be_checked()

    def test_recently_added_without_previews_saves_a_list_only_schedule(self, authed_page: Page, app_url: str) -> None:
        _seed_servers_for_schedule_modal(authed_page)
        captured = _capture_schedule_writes(authed_page, [])
        _open_new_schedule(authed_page, app_url)
        authed_page.locator("#scheduleName").fill("New arrivals: markers")
        authed_page.locator("#scheduleKindMarkers").check()
        authed_page.locator("#scheduleFilesRecent").check()
        expect(authed_page.locator("#newScheduleModal")).to_have_attribute("data-kind", "previews")
        authed_page.locator("#scheduleKindPreviews").uncheck()
        expect(authed_page.locator("#newScheduleModal")).to_have_attribute("data-kind", "intro_credits")

        expect(authed_page.locator("#scheduleLookbackGroup")).to_be_visible()
        expect(authed_page.locator("#scheduleSortByGroup")).to_be_hidden()
        expect(authed_page.locator("#scheduleScanFilters")).to_be_hidden()
        expect(authed_page.locator("#scheduleFilesHint")).to_contain_text("No previews are made")
        # Recently added nudges an untouched trigger to every 15 minutes.
        expect(authed_page.locator("#scheduleTypeInterval")).to_be_checked()
        expect(authed_page.locator("#scheduleIntervalValue")).to_have_value("15")
        authed_page.locator("#scheduleLookback").select_option("6")
        _save_schedule(authed_page, "/api/schedules")

        body = captured[0][1]
        assert body["config"] == {"job_kinds": ["intro_credits"], "job_type": "recently_added", "lookback_hours": 6}
        assert body["interval_minutes"] == 15

    def test_recently_added_with_previews_saves_every_ticked_kind_and_no_filters(
        self, authed_page: Page, app_url: str
    ) -> None:
        _seed_servers_for_schedule_modal(authed_page)
        captured = _capture_schedule_writes(authed_page, [])
        _open_new_schedule(authed_page, app_url)
        authed_page.locator("#scheduleName").fill("New arrivals")
        authed_page.locator("#scheduleKindMarkers").check()
        authed_page.locator("#scheduleFilesRecent").check()

        expect(authed_page.locator("#scheduleFilesHint")).to_contain_text("makes previews")
        _save_schedule(authed_page, "/api/schedules")

        assert captured[0][1]["config"] == {
            "job_kinds": ["previews", "intro_credits"],
            "job_type": "recently_added",
            "lookback_hours": 1,
        }


@pytest.mark.e2e
class TestScheduleListAndEditRoundTrip:
    def test_legacy_intro_credits_schedule_lists_its_chip_and_round_trips_through_edit(
        self, authed_page: Page, app_url: str
    ) -> None:
        _seed_servers_for_schedule_modal(authed_page)
        captured = _capture_schedule_writes(authed_page, [_INTRO_SCHEDULE])
        authed_page.goto(f"{app_url}/automation#schedules")
        authed_page.wait_for_load_state("domcontentloaded")
        row = authed_page.locator("#scheduleList tr", has_text="Weekly Intro & Credits")
        expect(row.locator(".schedule-kind-badge")).to_have_text(["Intro & Credits"], timeout=3000)
        expect(row.locator(".schedule-files-label")).to_have_text("Whole library")
        assert "Low" in (row.locator(".priority-badge").get_attribute("title") or "")

        row.locator('button[aria-label="Edit schedule"]').click()
        expect(authed_page.locator("#newScheduleForm")).to_be_visible(timeout=2000)

        expect(authed_page.locator("#scheduleKindMarkers")).to_be_checked()
        expect(authed_page.locator("#scheduleKindPreviews")).not_to_be_checked()
        expect(authed_page.locator("#scheduleFilesAll")).to_be_checked()
        expect(authed_page.locator("#scheduleSortByGroup")).to_be_hidden()
        _save_schedule(authed_page, "/api/schedules/sch-ic", method="PUT")

        assert [method for method, _ in captured] == ["PUT"]
        # Saved unchanged: the weekday survives the trip through the dialog's checkboxes.
        assert captured[0][1]["cron_expression"] == "0 3 * * 6"
        assert captured[0][1]["config"] == {
            "job_kinds": ["intro_credits"],
            "job_type": "full_library",
            "added_filter": "all",
        }
        assert captured[0][1]["priority"] is None

    def test_legacy_recently_added_schedule_shows_every_kind_and_keeps_its_lookback(
        self, authed_page: Page, app_url: str
    ) -> None:
        _seed_servers_for_schedule_modal(authed_page)
        # What normalize_schedule_config makes of a legacy {"job_type": "recently_added", "lookback_hours": 6}.
        schedule = {
            **_INTRO_SCHEDULE,
            "name": "New arrivals",
            "config": {"job_kinds": _ALL_KINDS, "job_type": "recently_added", "lookback_hours": 6},
        }
        captured = _capture_schedule_writes(authed_page, [schedule])
        authed_page.goto(f"{app_url}/automation#schedules")
        authed_page.wait_for_load_state("domcontentloaded")
        row = authed_page.locator("#scheduleList tr", has_text="New arrivals")
        expect(row.locator(".schedule-kind-badge")).to_have_text(
            ["Previews", "Intro & Credits", "Plex loudness"], timeout=3000
        )
        expect(row.locator(".schedule-files-label")).to_have_text("Recently added, last 6 hours")

        row.locator('button[aria-label="Edit schedule"]').click()
        expect(authed_page.locator("#newScheduleForm")).to_be_visible(timeout=2000)
        for kind_id in ("scheduleKindPreviews", "scheduleKindMarkers", "scheduleKindLoudness"):
            expect(authed_page.locator(f"#{kind_id}")).to_be_checked()
        expect(authed_page.locator("#scheduleFilesRecent")).to_be_checked()
        expect(authed_page.locator("#scheduleLookback")).to_have_value("6")
        _save_schedule(authed_page, "/api/schedules/sch-ic", method="PUT")

        assert captured[0][1]["config"] == {
            "job_kinds": _ALL_KINDS,
            "job_type": "recently_added",
            "lookback_hours": 6,
        }

    def test_edit_preselects_the_saved_libraries_and_keeps_the_server_pin(
        self, authed_page: Page, app_url: str
    ) -> None:
        _seed_servers_for_schedule_modal(authed_page)
        schedule = {
            **_INTRO_SCHEDULE,
            "library_id": "lib-2",
            "library_ids": ["lib-2"],
            "library_name": "Films",
            "server_id": "emby-1",
        }
        captured = _capture_schedule_writes(authed_page, [schedule])
        authed_page.goto(f"{app_url}/automation#schedules")
        authed_page.wait_for_load_state("domcontentloaded")
        authed_page.locator("#scheduleList tr", has_text="Weekly Intro & Credits").locator(
            'button[aria-label="Edit schedule"]'
        ).click()

        expect(authed_page.locator('.schedule-library-checkbox[data-server-id="emby-1"]')).to_be_checked(timeout=3000)
        expect(authed_page.locator("#scheduleLibraryAll")).not_to_be_checked()
        _save_schedule(authed_page, "/api/schedules/sch-ic", method="PUT")

        body = captured[0][1]
        assert (body["library_ids"], body["library_id"], body["server_id"]) == (["lib-2"], "lib-2", "emby-1")
        assert body["config"]["libraries"] == [{"server_id": "emby-1", "library_id": "lib-2"}]

    @staticmethod
    def _open_pinned_edit(authed_page: Page, app_url: str, **extra) -> list[tuple[str, dict]]:
        _seed_servers_for_schedule_modal(authed_page)
        schedule = {
            **_INTRO_SCHEDULE,
            "library_id": "lib-2",
            "library_ids": ["lib-2"],
            "library_name": "Films",
            "server_id": "emby-1",
            **extra,
        }
        captured = _capture_schedule_writes(authed_page, [schedule])
        authed_page.goto(f"{app_url}/automation#schedules")
        authed_page.wait_for_load_state("domcontentloaded")
        authed_page.locator("#scheduleList tr", has_text="Weekly Intro & Credits").locator(
            'button[aria-label="Edit schedule"]'
        ).click()
        expect(authed_page.locator('.schedule-library-checkbox[data-server-id="emby-1"]')).to_be_checked(timeout=3000)
        return captured

    def test_editing_a_pinned_schedule_to_all_libraries_clears_the_server_pin(
        self, authed_page: Page, app_url: str
    ) -> None:
        captured = self._open_pinned_edit(authed_page, app_url)
        authed_page.locator("#scheduleLibraryAll").check()
        _save_schedule(authed_page, "/api/schedules/sch-ic", method="PUT")

        body = captured[0][1]
        assert body["server_id"] == ""
        assert body["library_ids"] == []
        assert "libraries" not in body["config"]

    def test_editing_a_pinned_schedule_to_libraries_on_two_servers_clears_the_server_pin(
        self, authed_page: Page, app_url: str
    ) -> None:
        captured = self._open_pinned_edit(authed_page, app_url)
        authed_page.locator('.schedule-library-checkbox[data-server-id="plex-1"]').check()
        _save_schedule(authed_page, "/api/schedules/sch-ic", method="PUT")

        body = captured[0][1]
        assert body["server_id"] == ""
        assert sorted(body["library_ids"]) == ["1", "lib-2"]
        assert body["config"]["libraries"] == [
            {"server_id": "plex-1", "library_id": "1"},
            {"server_id": "emby-1", "library_id": "lib-2"},
        ]

    def test_edit_preselects_picks_on_two_servers_from_the_saved_pairs(self, authed_page: Page, app_url: str) -> None:
        pairs = [{"server_id": "plex-1", "library_id": "1"}, {"server_id": "emby-1", "library_id": "lib-2"}]
        captured = self._open_pinned_edit(
            authed_page,
            app_url,
            library_ids=["1", "lib-2"],
            library_id=None,
            server_id=None,
            config={"job_kinds": ["loudness"], "job_type": "full_library", "libraries": pairs},
        )
        expect(authed_page.locator('.schedule-library-checkbox[data-server-id="plex-1"]')).to_be_checked()
        expect(authed_page.locator('.schedule-library-checkbox[data-server-id="jf-1"]')).not_to_be_checked()
        _save_schedule(authed_page, "/api/schedules/sch-ic", method="PUT")

        body = captured[0][1]
        assert (body["server_id"], body["config"]["libraries"]) == ("", pairs)

    def test_a_slow_library_list_from_an_earlier_opening_leaves_the_edit_alone(
        self, authed_page: Page, app_url: str
    ) -> None:
        _seed_servers_for_schedule_modal(authed_page)
        schedule = {**_INTRO_SCHEDULE, "library_id": "lib-2", "library_ids": ["lib-2"], "server_id": "emby-1"}
        _capture_schedule_writes(authed_page, [schedule])
        held: list[Route] = []
        answer = {
            "libraries": [
                {"id": "lib-2", "name": "Films", "type": "movie", "server_id": "emby-1", "server_name": "Home Emby"}
            ]
        }
        authed_page.goto(f"{app_url}/automation#schedules")
        expect(authed_page.locator("#scheduleList tr", has_text="Weekly Intro & Credits")).to_be_visible()
        # Held only from here: the page's own loads are done, so each request below is one opening of the dialog.
        authed_page.wait_for_load_state("networkidle")
        authed_page.route("**/api/libraries**", lambda r: held.append(r))
        watch_modal_shown(authed_page, "newScheduleModal")
        authed_page.locator('button:has-text("Add schedule")').first.click()
        expect_modal_shown(authed_page, "newScheduleModal")
        wait_until(authed_page, lambda: len(held) == 1)
        authed_page.locator("#newScheduleModal .btn-close").click()
        expect(authed_page.locator("#newScheduleModal")).to_be_hidden()
        authed_page.locator("#scheduleList tr", has_text="Weekly Intro & Credits").locator(
            'button[aria-label="Edit schedule"]'
        ).click()
        wait_until(authed_page, lambda: len(held) == 2)

        _fulfill_json(held[1], answer)
        ticked = authed_page.locator('.schedule-library-checkbox[data-server-id="emby-1"]')
        expect(ticked).to_be_checked()
        with authed_page.expect_response("**/api/libraries**"):
            _fulfill_json(held[0], answer)
        settle(authed_page)

        expect(ticked).to_be_checked()
        expect(ticked).to_be_enabled()
        expect(authed_page.locator("#scheduleLibraryAll")).not_to_be_checked()

    def test_a_new_schedule_after_editing_starts_from_the_defaults(self, authed_page: Page, app_url: str) -> None:
        _seed_servers_for_schedule_modal(authed_page)
        schedule = {**_INTRO_SCHEDULE, "config": {"job_kinds": _ALL_KINDS, "job_type": "recently_added"}}
        _capture_schedule_writes(authed_page, [schedule])
        authed_page.goto(f"{app_url}/automation#schedules")
        authed_page.wait_for_load_state("domcontentloaded")
        row = authed_page.locator("#scheduleList tr", has_text="Weekly Intro & Credits")
        # Bootstrap ignores a close click while the modal is still opening (its dialog slides in after the fade).
        watch_modal_shown(authed_page, "newScheduleModal")
        row.locator('button[aria-label="Edit schedule"]').click()
        expect(authed_page.locator("#scheduleFilesRecent")).to_be_checked(timeout=2000)
        expect_modal_shown(authed_page, "newScheduleModal")
        authed_page.locator("#newScheduleModal .btn-close").click()
        expect(authed_page.locator("#newScheduleModal")).to_be_hidden(timeout=3000)

        authed_page.locator('button:has-text("Add schedule")').first.click()
        expect(authed_page.locator("#newScheduleForm")).to_be_visible(timeout=2000)

        expect(authed_page.locator("#scheduleKindPreviews")).to_be_checked()
        expect(authed_page.locator("#scheduleKindMarkers")).not_to_be_checked()
        expect(authed_page.locator("#scheduleKindLoudness")).not_to_be_checked()
        expect(authed_page.locator("#scheduleFilesAll")).to_be_checked()
        expect(authed_page.locator("#scheduleLookbackGroup")).to_be_hidden()


@pytest.mark.e2e
class TestScheduleKeepsWhatItCannotList:
    """Editing a schedule sends back what the dialog has no ready-made row or option for."""

    def test_libraries_of_an_off_server_and_a_turned_off_library_are_kept_until_unticked(
        self, authed_page: Page, app_url: str
    ) -> None:
        _seed_servers_for_schedule_modal(authed_page)
        servers = [
            {
                "id": "plex-1",
                "name": "Home Plex",
                "type": "plex",
                "enabled": True,
                "libraries": [{"id": "off-1", "name": "Old shows", "enabled": False}],
            },
            {
                "id": "emby-9",
                "name": "Cellar Emby",
                "type": "emby",
                "enabled": False,
                "libraries": [{"id": "lib-9", "name": "Cartoons", "enabled": True}],
            },
        ]
        mock_servers_list(authed_page, servers=servers)
        pairs = [
            {"server_id": "plex-1", "library_id": "1"},
            {"server_id": "plex-1", "library_id": "off-1"},
            {"server_id": "emby-9", "library_id": "lib-9"},
        ]
        schedule = {
            **_INTRO_SCHEDULE,
            "library_ids": ["1", "off-1", "lib-9"],
            "config": {"job_kinds": ["intro_credits"], "job_type": "full_library", "libraries": pairs},
        }
        captured = _capture_schedule_writes(authed_page, [schedule])
        authed_page.goto(f"{app_url}/automation#schedules")
        authed_page.wait_for_load_state("domcontentloaded")
        edit = authed_page.locator("#scheduleList tr", has_text="Weekly Intro & Credits").locator(
            'button[aria-label="Edit schedule"]'
        )
        watch_modal_shown(authed_page, "newScheduleModal")
        edit.click()
        kept = authed_page.locator("#scheduleLibraryList [data-kept-libraries]")
        expect(kept).to_contain_text("Saved in this schedule")
        expect(kept).to_contain_text("Old shows on Home Plex")
        expect(kept).to_contain_text("Cartoons on Cellar Emby")
        expect(kept).to_contain_text("Server disabled")
        expect(kept).to_contain_text("Turned off")
        expect(kept.locator("input:checked")).to_have_count(2)
        expect_modal_shown(authed_page, "newScheduleModal")

        _save_schedule(authed_page, "/api/schedules/sch-ic", method="PUT")

        assert captured[0][1]["config"]["libraries"] == pairs
        assert captured[0][1]["library_ids"] == ["1", "off-1", "lib-9"]

        expect(authed_page.locator("#newScheduleModal")).to_be_hidden()
        edit.click()
        expect(kept.locator("input:checked")).to_have_count(2)
        kept.locator('input[data-server-id="emby-9"]').uncheck()
        _save_schedule(authed_page, "/api/schedules/sch-ic", method="PUT")

        assert captured[1][1]["config"]["libraries"] == pairs[:2]

    def test_a_look_back_the_picker_does_not_offer_is_saved_as_it_was(self, authed_page: Page, app_url: str) -> None:
        _seed_servers_for_schedule_modal(authed_page)
        schedule = {
            **_INTRO_SCHEDULE,
            "config": {"job_kinds": ["previews"], "job_type": "recently_added", "lookback_hours": 48},
        }
        captured = _capture_schedule_writes(authed_page, [schedule])
        authed_page.goto(f"{app_url}/automation#schedules")
        authed_page.wait_for_load_state("domcontentloaded")
        watch_modal_shown(authed_page, "newScheduleModal")
        authed_page.locator("#scheduleList tr", has_text="Weekly Intro & Credits").locator(
            'button[aria-label="Edit schedule"]'
        ).click()
        expect(authed_page.locator("#scheduleLookback option:checked")).to_have_text("Last 2 days")
        expect_modal_shown(authed_page, "newScheduleModal")

        _save_schedule(authed_page, "/api/schedules/sch-ic", method="PUT")

        assert captured[0][1]["config"]["lookback_hours"] == 48
        expect(authed_page.locator("#newScheduleModal")).to_be_hidden()
        authed_page.locator('button:has-text("Add schedule")').first.click()
        expect(authed_page.locator("#scheduleLookback")).to_have_value("1")
        expect(authed_page.locator("#scheduleLookback option[data-stored]")).to_have_count(0)


@pytest.mark.e2e
class TestScheduleSavesOnce:
    def _open_named(self, page: Page, app_url: str) -> list[tuple[str, dict]]:
        _seed_servers_for_schedule_modal(page)
        captured = _capture_schedule_writes(page, [])
        page.goto(f"{app_url}/automation#schedules")
        page.wait_for_load_state("domcontentloaded")
        watch_modal_shown(page, "newScheduleModal")
        page.locator('button:has-text("Add schedule")').first.click()
        expect_modal_shown(page, "newScheduleModal")
        page.locator("#scheduleName").fill("Nightly")
        return captured

    def test_a_second_save_while_the_first_runs_is_ignored(self, authed_page: Page, app_url: str) -> None:
        captured = self._open_named(authed_page, app_url)

        authed_page.evaluate("() => Promise.all([saveSchedule(), saveSchedule()])")

        assert [method for method, _ in captured] == ["POST"]

    def test_a_save_while_the_dialog_fades_out_is_ignored(self, authed_page: Page, app_url: str) -> None:
        captured = self._open_named(authed_page, app_url)

        authed_page.evaluate(
            "() => { bootstrap.Modal.getInstance(document.getElementById('newScheduleModal')).hide();"
            " return saveSchedule(); }"
        )

        expect(authed_page.locator("#newScheduleModal")).to_be_hidden()
        assert captured == []


@pytest.mark.e2e
def test_a_start_time_inside_a_pause_window_is_warned_of_on_a_focusable_button(authed_page: Page, app_url: str) -> None:
    _seed_servers_for_schedule_modal(authed_page)
    _capture_schedule_writes(authed_page, [_INTRO_SCHEDULE])
    quiet = {"enabled": True, "windows": [{"start": "02:00", "end": "05:00", "days": []}]}
    authed_page.route("**/api/quiet-hours", lambda r: _fulfill_json(r, quiet))
    authed_page.goto(f"{app_url}/automation#schedules")

    warning = authed_page.locator("#scheduleList tr", has_text="Weekly Intro & Credits").locator("button.info-icon")
    expect(warning).to_have_attribute("aria-label", re.compile("inside a pause schedule window"))
    warning.focus()
    expect(warning).to_be_focused()


@pytest.mark.e2e
class TestScheduleListRowLayout:
    """Each row keeps the job chips under the name, which files under the library, and the schedule in words."""

    def test_row_puts_files_under_library_and_reads_schedule_and_next_run_in_words(
        self, authed_page: Page, app_url: str
    ) -> None:
        _seed_servers_for_schedule_modal(authed_page)
        nightly = {
            **_INTRO_SCHEDULE,
            "id": "sch-tv",
            "name": "TV Daily",
            "trigger_value": "0 2 * * 0,1,2,3,4,5,6",
            "library_name": "TV Shows",
            "stop_time": "07:00",
            "config": {"job_kinds": _ALL_KINDS, "job_type": "full_library"},
            "next_run": "2099-01-01T02:00:00",
        }
        recent = {
            **_INTRO_SCHEDULE,
            "id": "sch-new",
            "name": "New arrivals",
            "trigger_type": "interval",
            "trigger_value": "15",
            "config": {"job_kinds": ["previews", "intro_credits"], "job_type": "recently_added", "lookback_hours": 1},
        }
        _capture_schedule_writes(authed_page, [nightly, recent])
        authed_page.set_viewport_size({"width": 1400, "height": 900})
        authed_page.goto(f"{app_url}/automation#schedules")
        authed_page.wait_for_load_state("domcontentloaded")

        row = authed_page.locator("#scheduleList tr", has_text="TV Daily")
        cells = row.locator("td")
        expect(cells.nth(0).locator(".sched-kinds .schedule-kind-badge")).to_have_count(3, timeout=3000)
        expect(cells.nth(0).locator(".schedule-files-label")).to_have_count(0)
        expect(cells.nth(1).locator(".schedule-files-label")).to_have_text("Whole library")
        expect(cells.nth(2).locator(".sched-main")).to_have_text("Daily at 02:00")
        expect(cells.nth(2).locator(".sched-sub")).to_have_text("Stops at 07:00")
        expect(cells.nth(4).locator(".next")).to_contain_text("Jan")
        expect(cells.nth(4)).not_to_contain_text("2099-01-01")

        recent_row = authed_page.locator("#scheduleList tr", has_text="New arrivals")
        expect(recent_row.locator("td").nth(1).locator(".schedule-files-label")).to_have_text(
            "Recently added, last 1 hour"
        )
        expect(recent_row.locator("td").nth(2).locator(".sched-main")).to_have_text("Every 15 minutes")


def _mock_builtin_jobs(page: Page) -> list[tuple[str, dict]]:
    """Stateful mock of /api/schedules/builtin: a PUT changes what the next GET returns. Returns the PUT log."""
    state = {
        "library_health": {
            "id": "library_health",
            "name": "Library Health check",
            "enabled": True,
            "time": "03:00",
            "catch_up": True,
            "catch_up_max_files": 500,
            "next_run": "2030-01-01T03:00:00+00:00",
        },
        "check_servers": {
            "id": "check_servers",
            "name": "Check servers",
            "enabled": True,
            "time": "04:30",
            "intro_credits_on": False,
            "next_run": "2030-01-01T04:30:00+00:00",
        },
    }
    puts: list[tuple[str, dict]] = []

    def listing(route: Route) -> None:
        _fulfill_json(route, {"jobs": list(state.values())})

    def update(route: Route) -> None:
        job_id = route.request.url.rsplit("/", 1)[-1]
        changes = route.request.post_data_json
        puts.append((job_id, changes))
        state[job_id].update(changes)
        _fulfill_json(route, state[job_id])

    page.route("**/api/schedules/builtin", listing)
    page.route("**/api/schedules/builtin/*", update)
    return puts


@pytest.mark.e2e
class TestBuiltinJobsCard:
    def _open(self, page: Page, app_url: str) -> list[tuple[str, dict]]:
        _seed_servers_for_schedule_modal(page)
        puts = _mock_builtin_jobs(page)
        page.goto(f"{app_url}/automation#schedules")
        page.wait_for_load_state("domcontentloaded")
        expect(page.locator("#builtinJobList tr[data-builtin-id]")).to_have_count(2, timeout=5000)
        return puts

    def test_card_uses_the_schedule_table_columns_and_both_jobs_have_a_disable_button(
        self, authed_page: Page, app_url: str
    ) -> None:
        self._open(authed_page, app_url)

        headers = authed_page.locator("#section-schedules-builtin thead th")
        expect(headers).to_have_text(["Name", "Library", "Schedule", "Priority", "Next run", "Status", "Actions"])
        health = authed_page.locator('tr[data-builtin-id="library_health"]')
        check = authed_page.locator('tr[data-builtin-id="check_servers"]')
        expect(health).to_contain_text("Daily at 03:00")
        expect(check).to_contain_text("Daily at 04:30")
        expect(health.locator(".priority-badge")).to_have_text("Low")
        expect(check.locator(".priority-badge")).to_have_text("Low")
        for row in (health, check):
            expect(row.locator('button[title="Disable"]')).to_have_count(1)
            expect(row.locator('button[title="Run now"]')).to_have_count(1)
            expect(row.locator('button[title="Edit"]')).to_have_count(1)
        expect(check.locator(".pill")).to_contain_text("Idle")

    def test_editing_the_library_health_time_saves_and_updates_the_row(self, authed_page: Page, app_url: str) -> None:
        puts = self._open(authed_page, app_url)

        authed_page.locator('tr[data-builtin-id="library_health"] button[title="Edit"]').click()
        expect(authed_page.locator("#builtinJobTime")).to_be_visible(timeout=3000)
        authed_page.locator("#builtinJobTime").fill("02:15")
        authed_page.locator("#builtinJobSaveBtn").click()

        expect(authed_page.locator('tr[data-builtin-id="library_health"]')).to_contain_text("Daily at 02:15")
        assert puts[-1][0] == "library_health"
        assert puts[-1][1]["time"] == "02:15"

    def test_catch_up_switch_is_only_in_the_library_health_dialog(self, authed_page: Page, app_url: str) -> None:
        self._open(authed_page, app_url)

        watch_modal_shown(authed_page, "builtinJobModal")
        authed_page.locator('tr[data-builtin-id="check_servers"] button[title="Edit"]').click()
        expect(authed_page.locator("#builtinJobTime")).to_have_value("04:30", timeout=3000)
        expect_modal_shown(authed_page, "builtinJobModal")
        expect(authed_page.locator("#builtinJobCatchUp")).to_be_hidden()
        expect(authed_page.locator("#builtinJobEnabled")).to_be_attached()
        authed_page.locator("#builtinJobModal .btn-close").click()
        expect(authed_page.locator("#builtinJobModal")).to_be_hidden()

        authed_page.locator('tr[data-builtin-id="library_health"] button[title="Edit"]').click()
        expect(authed_page.locator("#builtinJobCatchUp")).to_be_visible(timeout=3000)

    def test_the_catch_up_hint_names_the_limit_the_server_sends(self, authed_page: Page, app_url: str) -> None:
        self._open(authed_page, app_url)
        # Not the shipped limit, so a number typed into the page would fail here.
        authed_page.evaluate("() => { _builtinJobs.find(j => j.id === 'library_health').catch_up_max_files = 37; }")

        authed_page.locator('tr[data-builtin-id="library_health"] button[title="Edit"]').click()

        expect(authed_page.locator("#builtinJobCatchUpSection .ov-hint")).to_contain_text("37 files or fewer")

    @pytest.mark.parametrize("job_id", ["library_health", "check_servers"])
    def test_the_dialog_enable_switch_saves_and_shows_the_off_hint(
        self, authed_page: Page, app_url: str, job_id: str
    ) -> None:
        puts = self._open(authed_page, app_url)

        authed_page.locator(f'tr[data-builtin-id="{job_id}"] button[title="Edit"]').click()
        expect(authed_page.locator("#builtinJobEnabled")).to_be_checked(timeout=3000)
        expect(authed_page.locator("#builtinJobOffHint")).to_be_hidden()
        authed_page.locator('label[for="builtinJobEnabled"]').click()
        expect(authed_page.locator("#builtinJobOffHint")).to_be_visible()
        authed_page.locator("#builtinJobSaveBtn").click()

        row = authed_page.locator(f'tr[data-builtin-id="{job_id}"]')
        expect(row.locator(".pill")).to_contain_text("Disabled", timeout=3000)
        assert puts[-1][0] == job_id
        assert puts[-1][1]["enabled"] is False

    @pytest.mark.parametrize("job_id", ["library_health", "check_servers"])
    def test_the_disable_button_turns_a_job_off_and_it_stays_off(
        self, authed_page: Page, app_url: str, job_id: str
    ) -> None:
        puts = self._open(authed_page, app_url)

        authed_page.locator(f'tr[data-builtin-id="{job_id}"] button[title="Disable"]').click()

        row = authed_page.locator(f'tr[data-builtin-id="{job_id}"]')
        expect(row.locator(".pill")).to_contain_text("Disabled", timeout=3000)
        assert puts[-1] == (job_id, {"enabled": False})
        authed_page.reload()
        expect(row.locator(".pill")).to_contain_text("Disabled", timeout=5000)
        expect(row.locator('button[title="Enable"]')).to_have_count(1)

    def test_turning_catch_up_off_persists(self, authed_page: Page, app_url: str) -> None:
        puts = self._open(authed_page, app_url)

        authed_page.locator('tr[data-builtin-id="library_health"] button[title="Edit"]').click()
        expect(authed_page.locator("#builtinJobCatchUp")).to_be_attached(timeout=3000)
        authed_page.locator('label[for="builtinJobCatchUp"]').click()
        authed_page.locator("#builtinJobSaveBtn").click()

        expect(authed_page.locator('tr[data-builtin-id="library_health"]')).to_contain_text("No catch-up jobs")
        assert puts[-1][1]["catch_up"] is False
        authed_page.reload()
        expect(authed_page.locator('tr[data-builtin-id="library_health"]')).to_contain_text(
            "No catch-up jobs", timeout=5000
        )


@pytest.mark.e2e
def test_a_failed_restore_shows_why_and_how_to_fix_it(authed_page: Page, app_url: str) -> None:
    authed_page.route(
        "**/api/schedules",
        lambda route: _fulfill_json(
            route,
            {"schedules": [], "load_status": {"status": "corrupt_json", "backup_path": "/config/schedules.json.bak"}},
        ),
    )
    error = "No backup could be read. Run chown on it."
    authed_page.route(
        "**/api/schedules/recover_from_backup",
        lambda route: _fulfill_json(route, {"status": "no_backup", "error": error}, status=409),
    )
    authed_page.goto(f"{app_url}/automation#schedules")
    authed_page.get_by_role("button", name="Recover from backup").click()
    accept_app_confirm(authed_page)

    toast = authed_page.locator("#toastNotification")
    expect(toast).to_contain_text("Couldn't restore schedules")
    expect(toast).to_contain_text(error)
