"""The setup wizard for Jellyfin, end to end: add the server with Quick Connect, then steps 3, 4 and 5.

Step 2 (library choice) is for Plex only. The media server is mocked in the browser, since the wizard app has no
Jellyfin to reach.
"""

from __future__ import annotations

import pytest
from playwright.sync_api import Page, expect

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

        # Jellyfin skips Plex-only Step 2 (library multi-select) and visits
        # Step 3 (path mappings + exclude paths — vendor parity, 3.8+).
        # The Plex config-folder block is hidden via #step3PlexConfigSection.
        expect(wizard_page.locator('div.setup-step[data-step="3"]')).to_have_class("setup-step active", timeout=5000)
        expect(wizard_page.locator("#step3PlexConfigSection")).to_be_hidden()
        wizard_page.locator("#step3Next").click()

        # Step 4 — GPU + processing options.
        expect(wizard_page.locator('div.setup-step[data-step="4"]')).to_have_class("setup-step active", timeout=5000)
        expect(wizard_page.locator("#gpuDetecting")).to_be_hidden(timeout=3000)
        wizard_page.locator("#thumbnailInterval").fill("7")
        wizard_page.locator("#thumbnailQuality").fill("6")
        wizard_page.locator("#step4Next").click()

        # Step 5 — security token.
        expect(wizard_page.locator('div.setup-step[data-step="5"]')).to_have_class("setup-step active")
        wizard_page.locator("#newToken").fill("jf-flow-token-42")
        wizard_page.locator("#confirmToken").fill("jf-flow-token-42")
        wizard_page.locator("#finishSetup").click()
        wizard_page.wait_for_url("**/", timeout=5000)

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
        assert mocks.tokens == [{"token": "jf-flow-token-42", "confirm_token": "jf-flow-token-42"}]
        assert mocks.completed, "POST /api/setup/complete never fired"
