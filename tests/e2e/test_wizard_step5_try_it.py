"""The setup wizard's last step: one preview is made for real, then what to do next."""

from __future__ import annotations

import pytest
from playwright.sync_api import Page, expect

from ._helpers import drive_wizard_to, expect_wizard_step
from ._mocks import (
    _fulfill_json,
    checked_file,
    mock_check_files,
    mock_first_preview,
    mock_readiness,
    mock_wizard,
    save_evidence,
)
from .conftest import accept_app_confirm

TRICKPLAY_OFF = {
    "id": "trickplay_movies",
    "label": "Movies: trickplay image extraction",
    "ok": False,
    "severity": "critical",
    "reason": "Jellyfin hides previews while this is off.",
    "recommended": True,
    "actions": {"enable": {"action": "apply_flag", "args": {"flag": "trickplay", "value": True, "library_ids": ["1"]}}},
}


@pytest.mark.e2e
class TestFirstPreview:
    def test_the_smallest_usable_file_is_made_and_shown(self, wizard_page: Page, app_url_wizard: str) -> None:
        mocks = mock_wizard(wizard_page)
        mock_check_files(
            wizard_page,
            [
                checked_file("Big", size=9000),
                checked_file(
                    "Small", size=10, server_path="/data/s.mkv", local_path="/media/s.mkv", title="Short film"
                ),
                checked_file("Broken", "unreadable", size=1, reason="No."),
            ],
        )
        started = mock_first_preview(wizard_page)
        drive_wizard_to(wizard_page, app_url_wizard, 3)
        wizard_page.locator("#step3Next").click()
        accept_app_confirm(wizard_page)  # one library can't be used
        wizard_page.locator("#step4Next").click()
        expect_wizard_step(wizard_page, 5)

        # Setup is saved before the job: leaving here leaves a working app.
        assert mocks.completed == [True]
        expect(wizard_page.locator("#tryLead")).to_contain_text("Make the previews of Short film first")
        wizard_page.get_by_role("button", name="Make previews", exact=True).click()

        expect(wizard_page.locator("#tryStatus")).to_have_text("Making previews: 42%")
        expect(wizard_page.locator("#tryTitle")).to_have_text("It works")
        expect(wizard_page.locator("#tryLead")).to_have_text("The previews for Short film are ready.")
        assert started == [{"file_paths": ["/media/s.mkv"], "server_id": "plex-1"}]
        # Spread over the film: the middle of each quarter.
        assert wizard_page.locator("#tryThumbnails img").evaluate_all("all => all.map(i => i.getAttribute('src'))") == [
            f"/api/bif/frame?path=%2Fplex%2Findex-sd.bif&index={index}" for index in (5, 15, 25, 35)
        ]
        expect(wizard_page.locator("#tryStart")).to_be_hidden()
        save_evidence(wizard_page, "setup-step5-done.png", full_page=True)

    def test_a_jellyfin_preview_is_shown_from_its_trickplay_sheets(
        self, wizard_page: Page, app_url_wizard: str
    ) -> None:
        mock_wizard(wizard_page)
        sheets = {"kind": "trickplay", "server_id": "jf-1", "sheets_dir": "/media/Film.trickplay/320 - 10x10"}
        mock_first_preview(wizard_page, preview={**sheets, "frame_count": 2, "tile_width": 10, "tile_height": 10})
        drive_wizard_to(wizard_page, app_url_wizard, 5)

        wizard_page.locator("#tryStart").click()

        thumbnails = wizard_page.locator("#tryThumbnails img")
        expect(thumbnails).to_have_count(2)
        expect(thumbnails.first).to_have_attribute(
            "src",
            "/api/bif/trickplay/frame?server_id=jf-1&sheets_dir=%2Fmedia%2FFilm.trickplay%2F320+-+10x10"
            "&index=0&tile_width=10&tile_height=10",
        )

    def test_a_failed_file_says_why_and_can_be_tried_again(self, wizard_page: Page, app_url_wizard: str) -> None:
        mock_wizard(wizard_page)
        mock_first_preview(wizard_page, reason="FFmpeg couldn't read this file")
        drive_wizard_to(wizard_page, app_url_wizard, 5)

        wizard_page.locator("#tryStart").click()

        expect(wizard_page.locator("#tryError")).to_have_text(
            "Couldn't make the previews: FFmpeg couldn't read this file"
        )
        mock_first_preview(wizard_page)
        wizard_page.get_by_role("button", name="Try again").click()
        expect(wizard_page.locator("#tryTitle")).to_have_text("It works")
        expect(wizard_page.locator("#tryError")).to_be_hidden()

    def test_without_a_usable_file_there_is_nothing_to_try(self, wizard_page: Page, app_url_wizard: str) -> None:
        mock_wizard(wizard_page)
        mock_check_files(wizard_page, [checked_file(status="empty")])
        drive_wizard_to(wizard_page, app_url_wizard, 5)

        expect(wizard_page.locator("#tryTitle")).to_have_text("Setup is finished")
        expect(wizard_page.locator("#tryStart")).to_be_hidden()
        expect(wizard_page.locator("#setupNextSteps")).not_to_contain_text("Make previews for everything")
        expect(wizard_page.locator("#setupNextSteps")).to_contain_text("Connect Sonarr and Radarr")


@pytest.mark.e2e
class TestNextSteps:
    def test_everything_starts_one_job_for_the_ticked_libraries(self, wizard_page: Page, app_url_wizard: str) -> None:
        mock_wizard(wizard_page)
        jobs: list[dict] = []
        wizard_page.route(
            "**/api/jobs",
            lambda route: jobs.append(route.request.post_data_json) or _fulfill_json(route, {"id": "j"}, status=201),
        )
        drive_wizard_to(wizard_page, app_url_wizard, 5)

        wizard_page.get_by_role("button", name="Start").click()

        expect(wizard_page.locator("#setupNextSteps")).to_contain_text("The job has started")
        assert jobs == [{"libraries": [{"server_id": "plex-1", "library_id": "1"}]}]

    def test_a_server_setting_that_hides_previews_is_fixed_here(self, wizard_page: Page, app_url_wizard: str) -> None:
        mock_wizard(wizard_page)
        mock_readiness(wizard_page, [TRICKPLAY_OFF])
        applied: list[dict] = []
        wizard_page.route(
            "**/api/servers/plex-1/health-check/apply",
            lambda route: applied.append(route.request.post_data_json) or _fulfill_json(route, {"ok": True}),
        )
        drive_wizard_to(wizard_page, app_url_wizard, 5)
        first = wizard_page.locator("#setupNextSteps > li").first
        expect(first).to_contain_text("Jellyfin hides previews while this is off.")

        first.get_by_role("button", name="Fix").click()

        expect(first).to_have_attribute("data-tone", "ok")
        assert applied == [{"set": [{"flag": "trickplay", "value": True, "library_ids": ["1"]}]}]

    @pytest.mark.parametrize(
        "action",
        [
            {"action": "install_plugin"},
            {"action": "apply_flag", "args": {"flag": "x"}, "confirm": {"kind": "button"}},
            None,
        ],
        ids=["plugin", "needs-a-confirmation", "by-hand"],
    )
    def test_a_setting_that_is_no_plain_switch_is_left_to_the_servers_page(
        self, wizard_page: Page, app_url_wizard: str, action: dict | None
    ) -> None:
        mock_wizard(wizard_page)
        mock_readiness(wizard_page, [{**TRICKPLAY_OFF, "actions": {"enable": action} if action else {}}])
        drive_wizard_to(wizard_page, app_url_wizard, 5)

        first = wizard_page.locator("#setupNextSteps > li").first
        expect(first.get_by_role("link", name="Open Servers")).to_have_attribute("href", "/servers")
        expect(first.get_by_role("button")).to_have_count(0)

    def test_a_check_that_fails_says_so(self, wizard_page: Page, app_url_wizard: str) -> None:
        mock_wizard(wizard_page)
        wizard_page.route(
            "**/api/servers/*/previews-readiness",
            lambda route: _fulfill_json(route, {"ok": False, "error": "Plex timed out"}, status=502),
        )
        drive_wizard_to(wizard_page, app_url_wizard, 5)

        first = wizard_page.locator("#setupNextSteps > li").first
        expect(first).to_contain_text("Couldn't check the settings of Home Plex")
        expect(first).to_contain_text("Plex timed out")
