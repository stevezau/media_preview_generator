"""The setup wizard's last step: one preview is made for real, then what to do next."""

from __future__ import annotations

import pytest
from playwright.sync_api import Page, Route, expect

from media_preview_generator.servers.plex_scheduled_jobs import HOLD_PREVIEWS_CHECK_ID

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


def trickplay_off(library_id: str = "1", **changes: object) -> dict:
    """Jellyfin's readiness row for a library whose trickplay is off, with the fix it offers."""
    return {
        "id": f"trickplay_{library_id}",
        "label": f"Library {library_id}: trickplay",
        "ok": False,
        "severity": "critical",
        "reason": "Jellyfin hides previews while this is off.",
        "recommended": True,
        "actions": {
            "enable": {
                "action": "apply_flag",
                "args": {"flag": "trickplay", "value": True, "library_ids": [library_id]},
                "confirm": {"kind": "button", "phrase": "", "body": "Turns on <code>trickplay</code>."},
            }
        },
        **changes,
    }


SHOWN_AT_NIGHT = {
    "id": HOLD_PREVIEWS_CHECK_ID,  # setup_steps.js looks for it
    "label": "New previews only show in Plex after its maintenance window (2:00 to 5:00)",
    "ok": False,
    "severity": "recommended",
    "reason": "Plex runs chapter thumbnails as a scheduled task.",
    "bulk": False,
    "fix_action": "enable",
    "actions": {
        "enable": {
            "action": "set_plex_jobs_for_previews",
            "args": {},
            "confirm": {
                "kind": "button",
                "phrase": "",
                "body": "<ul><li>Chapter thumbnails: when media is added</li></ul>",
            },
        }
    },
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
        looked_up: list[str] = []
        wizard_page.on(
            "request", lambda r: looked_up.append(r.url.split("?")[1]) if "/api/inspector/file?" in r.url else None
        )

        # Setup is saved before the job: leaving here leaves a working app.
        assert mocks.completed == [True]
        expect(wizard_page.locator("#tryLead")).to_contain_text("Make the previews of Short film first")
        wizard_page.get_by_role("button", name="Make previews", exact=True).click()

        expect(wizard_page.locator("#tryStatus")).to_have_text("Making previews: 42%")
        expect(wizard_page.locator("#tryTitle")).to_have_text("It works")
        expect(wizard_page.locator("#tryLead")).to_have_text("The previews for Short film are ready.")
        assert started == [{"file_paths": ["/media/s.mkv"], "server_id": "plex-1"}]
        assert looked_up == ["path=%2Fmedia%2Fs.mkv"]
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
        mock_first_preview(wizard_page, outcome="failed", reason="FFmpeg couldn't read this file", preview={})
        drive_wizard_to(wizard_page, app_url_wizard, 5)

        wizard_page.locator("#tryStart").click()

        expect(wizard_page.locator("#tryError")).to_have_text(
            "Couldn't make the previews: FFmpeg couldn't read this file"
        )
        mock_first_preview(wizard_page)
        wizard_page.get_by_role("button", name="Retry").click()
        expect(wizard_page.locator("#tryTitle")).to_have_text("It works")
        expect(wizard_page.locator("#tryError")).to_be_hidden()

    @pytest.mark.parametrize(
        ("error", "says"),
        [
            ("Home Plex didn't answer", "Home Plex didn't answer"),
            (None, "the job made no preview. The Dashboard has its log."),
        ],
        ids=["the-job-says-why", "no-reason"],
    )
    def test_a_job_that_failed_before_it_reached_the_file_says_why(
        self, wizard_page: Page, app_url_wizard: str, error: str | None, says: str
    ) -> None:
        mock_wizard(wizard_page)
        mock_first_preview(wizard_page, outcome="", ends="failed", error=error, preview={})
        drive_wizard_to(wizard_page, app_url_wizard, 5)

        wizard_page.locator("#tryStart").click()

        expect(wizard_page.locator("#tryError")).to_have_text(f"Couldn't make the previews: {says}")
        expect(wizard_page.get_by_role("button", name="Retry")).to_be_enabled()

    def test_an_app_too_busy_to_answer_for_a_while_is_asked_again(self, wizard_page: Page, app_url_wizard: str) -> None:
        mock_wizard(wizard_page)
        mock_first_preview(wizard_page)
        busy = [1, 2]

        def job(route: Route) -> None:
            if busy:
                busy.pop()
                _fulfill_json(route, {"error": "busy"}, status=503)
            else:
                route.fallback()

        wizard_page.route("**/api/jobs/job-1", job)
        drive_wizard_to(wizard_page, app_url_wizard, 5)

        wizard_page.locator("#tryStart").click()

        expect(wizard_page.locator("#tryTitle")).to_have_text("It works", timeout=15_000)
        assert busy == []

    def test_an_app_that_no_longer_answers_is_said(self, wizard_page: Page, app_url_wizard: str) -> None:
        mock_wizard(wizard_page)
        mock_first_preview(wizard_page)
        asked: list[str] = []
        wizard_page.route(
            "**/api/jobs/job-1",
            lambda route: asked.append(route.request.url) or _fulfill_json(route, {"error": "Gone away"}, status=503),
        )
        drive_wizard_to(wizard_page, app_url_wizard, 5)
        wizard_page.clock.install()

        wizard_page.locator("#tryStart").click()
        for _ in range(10):
            with wizard_page.expect_response("**/api/jobs/job-1"):
                wizard_page.clock.run_for(1000)

        expect(wizard_page.locator("#tryError")).to_have_text("Couldn't make the previews: Gone away")
        assert len(asked) == 10

    def test_a_cancelled_job_says_so(self, wizard_page: Page, app_url_wizard: str) -> None:
        mock_wizard(wizard_page)
        mock_first_preview(wizard_page, ends="cancelled")
        drive_wizard_to(wizard_page, app_url_wizard, 5)

        wizard_page.locator("#tryStart").click()

        expect(wizard_page.locator("#tryError")).to_have_text("Couldn't make the previews: the job was cancelled.")
        expect(wizard_page.get_by_role("button", name="Retry")).to_be_enabled()

    @pytest.mark.parametrize(
        ("outcome", "reason"),
        [("generated", "CPU fallback after GPU error: no decoder"), ("skipped_bif_exists", "The preview exists")],
        ids=["cpu-after-gpu-failed", "already-there"],
    )
    def test_a_preview_that_comes_with_a_reason_counts_as_made(
        self, wizard_page: Page, app_url_wizard: str, outcome: str, reason: str
    ) -> None:
        mock_wizard(wizard_page)
        mock_first_preview(wizard_page, outcome=outcome, reason=reason)
        drive_wizard_to(wizard_page, app_url_wizard, 5)

        wizard_page.locator("#tryStart").click()

        expect(wizard_page.locator("#tryTitle")).to_have_text("It works")
        expect(wizard_page.locator("#tryError")).to_be_hidden()

    def test_a_made_preview_the_server_has_no_file_for_asks_for_a_scan(
        self, wizard_page: Page, app_url_wizard: str
    ) -> None:
        mock_wizard(wizard_page)
        mock_first_preview(wizard_page, reason="CPU fallback after GPU error: no decoder", preview={})
        drive_wizard_to(wizard_page, app_url_wizard, 5)

        wizard_page.locator("#tryStart").click()

        expect(wizard_page.locator("#tryError")).to_have_text(
            "Couldn't show the previews: Home Plex still has an older copy of this video. "
            "Scan the library in Home Plex, then try again."
        )

    def test_a_file_check_that_failed_is_said_here_too(self, wizard_page: Page, app_url_wizard: str) -> None:
        mock_wizard(wizard_page)
        wizard_page.route(
            "**/api/servers/*/check-files",
            lambda route: _fulfill_json(route, {"error": "Plex timed out"}, status=502),
        )
        drive_wizard_to(wizard_page, app_url_wizard, 3)
        wizard_page.locator("#step3Next").click()
        accept_app_confirm(wizard_page)
        wizard_page.locator("#step4Next").click()

        expect_wizard_step(wizard_page, 5)
        expect(wizard_page.locator("#tryLead")).to_have_text("Couldn't check your files: Plex timed out")
        expect(wizard_page.locator("#tryStart")).to_be_hidden()

    def test_without_a_usable_file_there_is_nothing_to_try(self, wizard_page: Page, app_url_wizard: str) -> None:
        mock_wizard(wizard_page)
        mock_check_files(wizard_page, [checked_file(status="empty")])
        drive_wizard_to(wizard_page, app_url_wizard, 5)

        expect(wizard_page.locator("#tryTitle")).to_have_text("Setup is finished")
        expect(wizard_page.locator("#tryStart")).to_be_hidden()
        expect(wizard_page.locator("#tryLead")).to_contain_text("There is no video to try yet")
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

    def test_the_settings_that_hide_previews_are_changed_with_one_button(
        self, wizard_page: Page, app_url_wizard: str
    ) -> None:
        mock_wizard(wizard_page)
        mock_readiness(wizard_page, [trickplay_off("1"), trickplay_off("2")])
        applied: list[dict] = []
        wizard_page.route(
            "**/api/servers/plex-1/health-check/apply",
            lambda route: applied.append(route.request.post_data_json) or _fulfill_json(route, {"ok": True}),
        )
        drive_wizard_to(wizard_page, app_url_wizard, 5)
        rows = wizard_page.locator("#setupNextSteps > li[data-setting]")
        expect(rows).to_have_count(1)
        expect(rows).to_contain_text("Settings to change in Home Plex")
        # Two libraries, one change: it is described once.
        expect(rows.get_by_text("Turns on trickplay.")).to_have_count(1)

        mock_readiness(wizard_page)
        rows.get_by_role("button", name="Change them").click()

        expect(rows).to_have_text("Home Plex is set up to show these previews")
        assert applied == [
            {"set": [{"flag": "trickplay", "value": True, "library_ids": [library_id]}]} for library_id in ("1", "2")
        ]

    def test_a_library_that_refuses_its_changes_says_why_and_the_others_are_made(
        self, wizard_page: Page, app_url_wizard: str
    ) -> None:
        mock_wizard(wizard_page)
        save_beside = {"flag": "beside", "value": True, "library_ids": ["1"]}
        mock_readiness(
            wizard_page,
            [
                trickplay_off("1"),
                trickplay_off(id="beside_1", actions={"enable": {"action": "apply_flag", "args": save_beside}}),
                trickplay_off("2"),
            ],
        )
        applied: list[dict] = []
        wizard_page.route(
            "**/api/servers/plex-1/health-check/apply",
            lambda route: (
                applied.append(route.request.post_data_json)
                or _fulfill_json(
                    route,
                    {"ok": True} if len(applied) > 1 else {"ok": False, "error": "Jellyfin refused"},
                    status=200 if len(applied) > 1 else 502,
                )
            ),
        )
        drive_wizard_to(wizard_page, app_url_wizard, 5)

        wizard_page.get_by_role("button", name="Change them").click()

        expect(wizard_page.locator(".toast")).to_contain_text("Jellyfin refused")
        expect(wizard_page.get_by_role("button", name="Change them")).to_be_enabled()
        # One request for each library, so Jellyfin never gets half of one's settings.
        trickplay = {"flag": "trickplay", "value": True}
        assert applied == [
            {"set": [{**trickplay, "library_ids": ["1"]}, save_beside]},
            {"set": [{**trickplay, "library_ids": ["2"]}]},
        ]

    def test_plex_showing_previews_only_at_night_is_said_and_can_be_changed(
        self, wizard_page: Page, app_url_wizard: str
    ) -> None:
        mock_wizard(wizard_page)
        other = {**SHOWN_AT_NIGHT, "id": "scheduled_scan", "label": "Scan my library periodically"}
        mock_readiness(wizard_page, [SHOWN_AT_NIGHT, other])
        changed: list[str] = []
        wizard_page.route(
            "**/api/servers/plex-1/plex-scheduled-jobs",
            lambda route: changed.append(route.request.method) or _fulfill_json(route, {"ok": True, "error": ""}),
        )
        drive_wizard_to(wizard_page, app_url_wizard, 5)
        # Other recommendations wait on the Servers page.
        rows = wizard_page.locator("#setupNextSteps > li[data-setting]")
        expect(rows).to_have_count(1)
        expect(rows).to_contain_text("New previews only show in Plex after its maintenance window (2:00 to 5:00)")
        expect(rows).to_contain_text("Chapter thumbnails: when media is added")

        mock_readiness(wizard_page)
        rows.get_by_role("button", name="Change them").click()

        expect(rows).to_have_attribute("data-tone", "ok")
        assert changed == ["POST"]

    def test_plex_settings_this_app_may_not_change_are_still_explained(
        self, wizard_page: Page, app_url_wizard: str
    ) -> None:
        mock_wizard(wizard_page)
        mock_readiness(wizard_page, [{**SHOWN_AT_NIGHT, "actions": {}}])
        drive_wizard_to(wizard_page, app_url_wizard, 5)

        rows = wizard_page.locator("#setupNextSteps > li[data-setting]")
        expect(rows).to_contain_text("Plex runs chapter thumbnails as a scheduled task.")
        expect(rows.locator("a, button")).to_have_count(0)

    @pytest.mark.parametrize(
        ("action", "bulk"),
        [
            ({"action": "install_plugin"}, None),
            ({"action": "apply_flag", "args": {"flag": "x"}, "confirm": {"kind": "type", "phrase": "delete"}}, None),
            ({"action": "apply_flag", "args": {"flag": "x"}}, False),
            (None, None),
        ],
        ids=["plugin", "typed-confirmation", "reaches-further", "by-hand"],
    )
    def test_a_setting_that_is_no_plain_switch_is_left_to_the_servers_page(
        self, wizard_page: Page, app_url_wizard: str, action: dict | None, bulk: bool | None
    ) -> None:
        mock_wizard(wizard_page)
        mock_readiness(wizard_page, [trickplay_off(actions={"enable": action} if action else {}, bulk=bulk)])
        drive_wizard_to(wizard_page, app_url_wizard, 5)

        rows = wizard_page.locator("#setupNextSteps > li[data-setting]")
        expect(rows).to_contain_text("Jellyfin hides previews while this is off.")
        expect(rows.get_by_role("link", name="Open Servers")).to_have_attribute("href", "/servers")
        expect(rows.get_by_role("button")).to_have_count(0)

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
