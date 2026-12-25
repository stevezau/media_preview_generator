"""End-to-end happy-path wizard flows per vendor.

These tests walk the wizard from step 1 → completion, asserting the
expected per-step transitions + the final POST sequence. Per-step
mechanics are covered in the per-step files; this file covers the
*sequencing* — i.e. step 4 follows step 3 follows step 2, etc.
"""

from __future__ import annotations

import pytest
from playwright.sync_api import Page, expect

from ._helpers import drive_wizard_to, expect_wizard_step
from ._mocks import (
    capture_servers_save,
    mock_emby_password_auth,
    mock_servers_test_connection,
    mock_wizard,
)

# What the step 4 fields are changed to (the defaults are 10 s, quality 4 and 2 FFmpeg threads).
_DEVICES = [{"device": f"/dev/nvidia{n}", "name": f"Test GPU {n}", "type": "nvidia"} for n in (0, 1)]
_PROCESSING = {
    "gpu_config": [{**_DEVICES[0], "ffmpeg_threads": 3}, {**_DEVICES[1], "ffmpeg_threads": 2}],
    "thumbnail_interval": 7,
    "thumbnail_quality": 6,
}


def _change_processing_and_continue(page: Page) -> None:
    expect(page.locator("#gpuDetecting")).to_be_hidden()
    page.locator(".gpu-tuning-threads").first.fill("3")
    page.locator("#thumbnailInterval").fill("7")
    page.locator("#thumbnailQuality").fill("6")
    page.locator("#step4Next").click()


def _finish_with_token(page: Page, token: str) -> None:
    expect_wizard_step(page, 5)
    page.locator("#newToken").fill(token)
    page.locator("#confirmToken").fill(token)
    page.locator("#finishSetup").click()
    page.wait_for_url("**/", timeout=5000)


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
        _finish_with_token(wizard_page, "happy-path-token-1")

        saved = mocks.settings_saved
        # Step 2's Next saves the signed-in connection and the picks, each with the name and type Plex gave.
        assert _saved_with(saved, "selected_libraries") == [
            {
                "plex_url": "http://plex.local:32400",
                "plex_name": "Plex Server",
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
        assert mocks.tokens == [{"token": "happy-path-token-1", "confirm_token": "happy-path-token-1"}]
        assert mocks.completed, "complete never fired"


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
        mock_emby_password_auth(wizard_page, ok=True)
        mock_servers_test_connection(wizard_page, ok=True)
        created = capture_servers_save(wizard_page, vendor="emby")

        wizard_page.goto(f"{app_url_wizard}/setup")
        wizard_page.wait_for_load_state("domcontentloaded")
        wizard_page.locator('.wizard-vendor-btn[data-vendor="emby"]').click()
        wizard_page.locator("#serverUrl").fill("http://emby.local:8096")
        wizard_page.locator("#serverName").fill("Test Emby")
        wizard_page.locator("#authUsername").fill("admin")
        wizard_page.locator("#authPassword").fill("hunter2")
        wizard_page.locator("#step-connect-test").click()
        expect(wizard_page.locator("#connectResult")).to_contain_text("Connected")
        wizard_page.locator("#step-result-save").click()

        # Emby visits step 3 (path mappings + exclude paths — vendor parity);
        # only Plex-specific Step 2 (library multi-select) is skipped. The
        # Plex config-folder block on step 3 is hidden via JS for non-Plex.
        expect_wizard_step(wizard_page, 3)
        expect(wizard_page.locator("#step3PlexConfigSection")).to_be_hidden()
        wizard_page.locator("#step3Next").click()

        expect_wizard_step(wizard_page, 4)
        _change_processing_and_continue(wizard_page)
        _finish_with_token(wizard_page, "emby-flow-token-9")

        assert created == [
            {
                "type": "emby",
                "name": "Test Emby",
                "url": "http://emby.local:8096",
                "auth": {"method": "password", "access_token": "emby-tok", "user_id": "emby-user-1"},
                "verify_ssl": True,
            }
        ]
        assert _saved_with(mocks.settings_saved, "gpu_config") == [_PROCESSING]
        assert mocks.tokens == [{"token": "emby-flow-token-9", "confirm_token": "emby-flow-token-9"}]
        assert mocks.completed, "complete never fired"
