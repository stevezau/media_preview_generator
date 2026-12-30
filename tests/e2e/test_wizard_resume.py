"""Setup wizard resume: vendor-safe restore of a saved server, and the file path check."""

from __future__ import annotations

import pytest
from playwright.sync_api import expect

from ._helpers import _resume, connect_plex_by_hand, expect_wizard_step, wait_until
from ._mocks import (
    _fulfill_json,
    capture_settings_save,
    mock_plex_libraries,
    mock_servers_list,
    mock_setup_state,
    mock_setup_status,
    mock_validate_plex_config_folder,
    mock_wizard,
)

pytestmark = pytest.mark.e2e


@pytest.mark.parametrize("vendor", ["emby", "jellyfin"])
def test_resume_restores_vendor_paths_and_updates_only_that_server(wizard_page, app_url_wizard, vendor):
    saves, updates = _resume(wizard_page, vendor)
    wizard_page.goto(app_url_wizard + "/setup")
    expect(wizard_page.locator("#setupResumeNotice")).to_contain_text("Home " + vendor.title())
    expect(wizard_page.locator("#step3PlexConfigSection")).to_be_hidden()
    expect(wizard_page.locator("#setupProgressCurrent")).to_have_text("Step 2 of 4 · Files")
    expect(wizard_page.locator(".pm-local")).to_have_value("/media")
    expect(wizard_page.locator(".ep-value")).to_have_value("/media/trailers")
    wizard_page.locator("#step3Next").click()
    expect(wizard_page.locator('[data-step="4"].setup-step')).to_be_visible()
    assert updates[0]["path_mappings"][0]["local_prefix"] == "/media"
    assert [(lib["id"], lib["enabled"]) for lib in updates[0]["libraries"]] == [("1", True)]
    assert saves[-1]["data"]["chosenEjServerId"] == "saved-server"
    assert "selectedServer" not in saves[-1]["data"]
    assert "token" not in str(saves).lower()
    wizard_page.reload()
    expect(wizard_page.locator('[data-step="4"].setup-step')).to_be_visible()
    wizard_page.locator("#step4Back").click()
    expect(wizard_page.locator(".pm-local")).to_have_value("/media")


def test_a_saved_last_step_resumes_on_hardware(wizard_page, app_url_wizard):
    mock_wizard(wizard_page)
    mock_setup_status(wizard_page, plex_authenticated=True)
    mock_setup_state(wizard_page, current_step=5, state={"chosenVendor": "plex"})

    wizard_page.goto(app_url_wizard + "/setup")

    expect_wizard_step(wizard_page, 4)


def test_missing_resume_server_stays_at_safe_vendor_picker(wizard_page, app_url_wizard):
    saves, updates = _resume(wizard_page, "jellyfin", missing=True)
    wizard_page.goto(app_url_wizard + "/setup")
    expect(wizard_page.locator("#setupResumeNotice")).to_contain_text("unavailable")
    expect(wizard_page.locator('[data-step="1"].setup-step')).to_be_visible()
    assert not saves and not updates


def test_real_file_preview_uses_draft_mapping_and_reports_error(wizard_page, app_url_wizard):
    _resume(wizard_page, "emby")
    captured = []

    def preview(route):
        captured.append(route.request.post_data_json)
        _fulfill_json(
            route,
            {
                "local_path": "/draft/Movie.mkv",
                "exists": True,
                "is_file": True,
                "readable": True,
                "mapping_applied": True,
            },
        )

    wizard_page.route("**/api/setup/preview-file-path", preview)
    wizard_page.goto(app_url_wizard + "/setup")
    wizard_page.locator(".pm-local").fill("/draft")
    wizard_page.locator("#setupSamplePath").fill("/server/Movie.mkv")
    wizard_page.locator("#setupCheckFile").click()
    expect(wizard_page.locator("#setupPathPreviewResult")).to_contain_text("File found and readable")
    assert captured[0]["path_mappings"][0]["local_prefix"] == "/draft"
    wizard_page.locator("#setupSamplePath").fill("/server/Missing.mkv")
    expect(wizard_page.locator("#setupPathPreviewResult")).to_be_empty()
    wizard_page.route(
        "**/api/setup/preview-file-path",
        lambda route: _fulfill_json(route, {"error": "Outside allowed root"}, status=400),
    )
    wizard_page.locator("#setupCheckFile").click()
    expect(wizard_page.locator("#setupPathPreviewResult")).to_contain_text("Outside allowed root")
    expect(wizard_page.locator("#setupCheckFile")).to_be_enabled()


def test_pending_resume_cannot_override_new_vendor_choice(wizard_page, app_url_wizard):
    _resume(wizard_page, "emby")
    pending = []
    wizard_page.route("**/api/servers/saved-server", lambda route: pending.append(route))
    with wizard_page.expect_request("**/api/servers/saved-server"):
        wizard_page.goto(app_url_wizard + "/setup")
    # The browser announces the request before the route handler holds it.
    wait_until(wizard_page, lambda: pending)
    wizard_page.locator('.wizard-vendor-btn[data-vendor="plex"]').click()
    with wizard_page.expect_response("**/api/servers/saved-server") as stale:
        _fulfill_json(pending[0], {"id": "saved-server", "type": "emby", "name": "Old Emby"})
    stale.value.finished()
    # The page has acted on the stale answer once a task queued after it has run.
    wizard_page.evaluate("new Promise(resolve => setTimeout(resolve, 0))")
    expect(wizard_page.locator("#plexSignInPanel")).to_be_visible()
    expect(wizard_page.locator('[data-step="1"].setup-step')).to_be_visible()
    expect(wizard_page.locator("#setupResumeNotice")).to_have_count(0)


def test_failed_emby_paths_do_not_disable_new_plex_paths(wizard_page, app_url_wizard):
    _resume(wizard_page, "emby")
    calls = []

    def server(route):
        calls.append(
            {
                "method": route.request.method,
                "body": route.request.post_data_json if route.request.method != "GET" else None,
            }
        )
        _fulfill_json(
            route, {"id": "saved-server", "type": "emby", "name": "Emby"}, status=200 if len(calls) == 1 else 503
        )

    wizard_page.route("**/api/servers/saved-server", server)
    saved_settings = capture_settings_save(wizard_page)
    mock_servers_list(wizard_page, [{"id": "plex-1", "type": "plex", "name": "Home Plex", "libraries": []}])
    mock_plex_libraries(wizard_page)
    mock_validate_plex_config_folder(wizard_page, valid=True)
    wizard_page.goto(app_url_wizard + "/setup")
    expect(wizard_page.locator("#setupResumeNotice")).to_contain_text("Couldn't load the saved paths")
    expect(wizard_page.locator("#step3Next")).to_be_disabled()
    wizard_page.locator("#step3Back").click()
    connect_plex_by_hand(wizard_page)
    wizard_page.locator("#step1Next").click()
    wizard_page.locator(".library-card").first.click()
    wizard_page.locator("#step2Next").click()
    expect(wizard_page.locator("#step3PlexConfigSection")).to_be_visible()
    expect(wizard_page.locator("#step3Next")).to_be_enabled()
    wizard_page.locator("#setupAdvancedDetails").evaluate("el => el.open = true")
    wizard_page.locator(".pm-remote").fill("/plex-movies")
    wizard_page.locator(".pm-local").fill("/only-plex")
    wizard_page.locator("#step3Next").click()
    expect(wizard_page.locator('[data-step="4"].setup-step')).to_be_visible()
    assert saved_settings[-1]["path_mappings"][0]["local_prefix"] == "/only-plex"
    assert all(call["method"] == "GET" for call in calls)
