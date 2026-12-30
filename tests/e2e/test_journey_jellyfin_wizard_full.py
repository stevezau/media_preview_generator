"""The setup wizard for Jellyfin, end to end: add the server with Quick Connect, then steps 3, 4 and 5.

Step 2 (library choice) is for Plex only. The media server is mocked in the browser, since the wizard app has no
Jellyfin to reach.
"""

from __future__ import annotations

import pytest
from playwright.sync_api import Page, expect

from ._helpers import expect_wizard_step
from ._mocks import (
    capture_servers_save,
    mock_jellyfin_quick_connect,
    mock_servers_test_connection,
    mock_wizard,
)


@pytest.mark.e2e
class TestJellyfinFullWizard:
    def test_jellyfin_quick_connect_walk_to_finish(self, wizard_page: Page, app_url_wizard: str) -> None:
        mocks = mock_wizard(wizard_page)
        polls = mock_jellyfin_quick_connect(
            wizard_page,
            code="JFCODE7",
            poll_attempts_until_authenticated=2,
        )
        mock_servers_test_connection(wizard_page, ok=True, server_name="Test Jellyfin")
        captured_servers = capture_servers_save(wizard_page, vendor="jellyfin")

        # Step 1 — vendor pick + Quick Connect.
        wizard_page.goto(f"{app_url_wizard}/setup")
        wizard_page.wait_for_load_state("domcontentloaded")
        wizard_page.locator('.wizard-vendor-btn[data-vendor="jellyfin"]').click()
        expect(wizard_page.locator("#ejConnectPanel")).to_be_visible()

        wizard_page.locator("#serverUrl").fill("http://jellyfin.local:8096")
        wizard_page.locator("#serverName").fill("Test Jellyfin")

        # Switch to Quick Connect auth method and walk the device-code flow.
        wizard_page.locator("#auth-quick").check()
        card = wizard_page.locator("#quickConnectCode")
        wizard_page.locator("#quickConnectStart").click()
        # The mocked initiate returns code="JFCODE7"; the panel renders it.
        expect(card).to_contain_text("JFCODE7", timeout=3000)
        expect(card).to_contain_text("Waiting for approval")
        # The page polls every 2 s and keeps waiting through the first answer; the second says approved.
        expect(card).to_contain_text("Approved", timeout=8000)
        assert polls == [False, True]

        # Test the connection through the connection-test panel.
        wizard_page.locator("#step-connect-test").click()
        expect(wizard_page.locator("#connectResult")).to_contain_text("Connected", timeout=5000)
        wizard_page.locator("#step-result-save").click()

        # Step 3: libraries ticked and one file of each checked. No Plex config folder.
        expect_wizard_step(wizard_page, 3)
        expect(wizard_page.locator("#step3PlexConfigSection")).to_be_hidden()
        expect(wizard_page.locator("#step3LibraryGrid .library-card")).to_have_count(2)
        expect(wizard_page.locator("#fileCheckRows li")).to_have_count(1)
        wizard_page.locator("#step3Next").click()

        # Step 4: hardware, with the thumbnail options under Advanced.
        expect_wizard_step(wizard_page, 4)
        expect(wizard_page.locator("#step4Next")).to_be_enabled()
        wizard_page.locator("#setupHardwareAdvanced > summary").click()
        wizard_page.locator("#thumbnailInterval").fill("7")
        wizard_page.locator("#thumbnailQuality").fill("6")
        wizard_page.locator("#step4Next").click()

        # Step 5: setup is saved.
        expect_wizard_step(wizard_page, 5)

        assert captured_servers == [
            {
                "type": "jellyfin",
                "name": "Test Jellyfin",
                "url": "http://jellyfin.local:8096",
                "auth": {"method": "quick_connect", "access_token": "jf-qc-tok", "user_id": "jf-qc-user"},
                "verify_ssl": True,
            }
        ]
        (processing,) = [body for body in mocks.settings_saved if "gpu_config" in body]
        assert processing["thumbnail_interval"] == 7
        assert processing["thumbnail_quality"] == 6
        assert [(g["device"], g["ffmpeg_threads"]) for g in processing["gpu_config"]] == [
            ("/dev/nvidia0", 2),
            ("/dev/nvidia1", 2),
        ]
        assert mocks.files_checked == [{"server_id": "srv-test-1", "path_mappings": [], "library_ids": ["1", "2"]}]
        assert mocks.completed == [True]
