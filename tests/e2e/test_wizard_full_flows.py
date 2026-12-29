"""End-to-end happy-path wizard flows per vendor.

These tests walk the wizard from step 1 → completion, asserting the
expected per-step transitions + the final POST sequence. Per-step
mechanics are covered in the per-step files; this file covers the
*sequencing* — i.e. step 4 follows step 3 follows step 2, etc.
"""

from __future__ import annotations

import pytest
from playwright.sync_api import Page, Route, expect

from ._helpers import add_emby_server, drive_wizard_to, expect_wizard_step
from ._mocks import capture_servers_save, mock_check_files, mock_wizard

# What the step 4 fields are changed to (the defaults are 10 s, quality 4 and 2 FFmpeg threads).
_DEVICES = [{"device": f"/dev/nvidia{n}", "name": f"Test GPU {n}", "type": "nvidia"} for n in (0, 1)]
_PROCESSING = {
    "gpu_config": [{**_DEVICES[0], "ffmpeg_threads": 3}, {**_DEVICES[1], "ffmpeg_threads": 2}],
    "thumbnail_interval": 7,
    "thumbnail_quality": 6,
}


def _change_processing_and_continue(page: Page) -> None:
    expect(page.locator("#step4Next")).to_be_enabled()
    page.locator("#setupHardwareAdvanced > summary").click()
    page.locator(".gpu-tuning-threads").first.fill("3")
    page.locator("#thumbnailInterval").fill("7")
    page.locator("#thumbnailQuality").fill("6")
    page.locator("#step4Next").click()


def _expect_finished(page: Page) -> None:
    expect_wizard_step(page, 5)
    expect(page.locator("#setupToDashboard")).to_have_attribute("href", "/")


def _saved_with(saved: list[dict], key: str) -> list[dict]:
    return [body for body in saved if key in body]


@pytest.mark.e2e
class TestPlexHappyPath:
    def test_plex_full_wizard_completes(self, wizard_page: Page, app_url_wizard: str) -> None:
        mocks = mock_wizard(wizard_page)

        drive_wizard_to(wizard_page, app_url_wizard, 2)
        wizard_page.locator(".library-card").first.click()
        wizard_page.locator(".library-card").nth(1).click()
        wizard_page.locator("#step2Next").click()

        expect_wizard_step(wizard_page, 3)
        wizard_page.locator("#wizardPlexConfigFolder").fill("/config/plex")
        wizard_page.locator("#step3Next").click()

        expect_wizard_step(wizard_page, 4)
        _change_processing_and_continue(wizard_page)
        _expect_finished(wizard_page)

        saved = mocks.settings_saved
        # Step 2's Next saves the signed-in connection and the picks, each with the name and type Plex gave.
        assert _saved_with(saved, "selected_libraries") == [
            {
                "plex_url": "http://plex.local:32400",
                "plex_name": "Attic Plex",
                "plex_verify_ssl": True,
                "plex_token": "tok",
                "selected_libraries": [
                    {"id": "1", "name": "Movies", "type": "movie"},
                    {"id": "2", "name": "TV Shows", "type": "show"},
                ],
            }
        ]
        assert _saved_with(saved, "plex_config_folder") == [
            {"plex_config_folder": "/config/plex", "path_mappings": [], "exclude_paths": []}
        ]
        assert _saved_with(saved, "gpu_config") == [_PROCESSING]
        assert mocks.files_checked == [{"server_id": "plex-1", "path_mappings": []}]
        assert mocks.workers_added == [True]
        assert mocks.completed == [True]


@pytest.mark.e2e
class TestProgressBar:
    def test_the_line_after_a_finished_step_is_the_done_colour(self, wizard_page: Page, app_url_wizard: str) -> None:
        mock_wizard(wizard_page)

        drive_wizard_to(wizard_page, app_url_wizard, 2)

        line = wizard_page.locator(".step-connector.completed").first
        done = wizard_page.evaluate(
            """() => {
                const probe = document.body.appendChild(document.createElement('div'));
                probe.style.backgroundColor = 'var(--ok)';
                const colour = getComputedStyle(probe).backgroundColor;
                probe.remove();
                return colour;
            }"""
        )
        expect(line).to_have_css("background-color", done)


@pytest.mark.e2e
class TestEmbyHappyPath:
    def test_emby_skips_step2_visits_step3(self, wizard_page: Page, app_url_wizard: str) -> None:
        mocks = mock_wizard(wizard_page)
        created = capture_servers_save(wizard_page, vendor="emby")
        patched: list[dict] = []

        def record_patch(route: Route) -> None:
            if route.request.method == "PATCH":
                patched.append(route.request.post_data_json)
            route.fallback()

        wizard_page.route("**/api/servers/srv-test-1", record_patch)

        asked = mock_check_files(wizard_page, saves_beside=True)

        # Only Plex has step 2: libraries are ticked on step 3, and there is no Plex config folder.
        add_emby_server(wizard_page, app_url_wizard)
        expect(wizard_page.locator("#setupProgressCurrent")).to_have_text("Step 2 of 4 · Files")
        expect(wizard_page.locator("#step3PlexConfigSection")).to_be_hidden()
        expect(wizard_page.locator("#step3LibraryGrid .library-card")).to_have_count(2)
        expect(wizard_page.locator("#fileCheckRows")).to_contain_text("and save its preview beside it")
        wizard_page.locator("#step3Next").click()

        expect_wizard_step(wizard_page, 4)
        _change_processing_and_continue(wizard_page)
        _expect_finished(wizard_page)

        assert created == [
            {
                "type": "emby",
                "name": "Test Emby",
                "url": "http://emby.local:8096",
                "auth": {"method": "password", "access_token": "emby-tok", "user_id": "emby-user-1"},
                "verify_ssl": True,
            }
        ]
        assert asked == [{"server_id": "srv-test-1", "path_mappings": [], "library_ids": ["1", "2"]}]
        (paths,) = patched
        assert (paths["path_mappings"], paths["exclude_paths"]) == ([], [])
        assert [(lib["id"], lib["enabled"]) for lib in paths["libraries"]] == [("1", True), ("2", True)]
        assert _saved_with(mocks.settings_saved, "gpu_config") == [_PROCESSING]
        assert mocks.completed == [True]
