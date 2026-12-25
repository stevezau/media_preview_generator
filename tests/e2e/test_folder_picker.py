"""E2E tests for the shared folder picker modal (folder_picker.js)."""

from __future__ import annotations

from urllib.parse import parse_qs, urlparse

import pytest
from playwright.sync_api import Page, Request, expect

from ._helpers import drive_wizard_to, expect_modal_shown, watch_modal_shown
from ._mocks import (
    _fulfill_json,
    capture_posts,
    capture_settings_save,
    mock_browse_directories,
    mock_dashboard_defaults,
    mock_plex_libraries,
    mock_setup_status,
    mock_validate_plex_config_folder,
)


def _open_picker_via_wizard(page: Page, app_url: str, start: str | None = None) -> None:
    """Drive to wizard step 3 and click the Plex config folder Browse button, with ``start`` typed in the field."""
    drive_wizard_to(page, app_url, 3)
    if start is not None:
        # The saved folder lands in the field when the step's settings arrive; typing before that is overwritten.
        expect(page.locator("#step3Next")).to_be_enabled()
        page.locator("#wizardPlexConfigFolder").fill(start)
    watch_modal_shown(page, "folderPickerModal")  # Pick and ✕ are ignored while it opens
    page.locator("#wizardPlexConfigFolderBrowseBtn").click()
    expect(page.locator("#folderPickerModal")).to_be_visible(timeout=2000)
    expect_modal_shown(page, "folderPickerModal")


def _browse_queries(page: Page) -> list[dict[str, list[str]]]:
    """The query string of each browse request the page sends from now on."""
    queries: list[dict[str, list[str]]] = []

    def record(request: Request) -> None:
        url = urlparse(request.url)
        if url.path == "/api/system/browse":
            queries.append(parse_qs(url.query))

    page.on("request", record)
    return queries


def _go_to(page: Page, path: str) -> None:
    """Type ``path`` into the picker and wait until the picker has moved there."""
    page.locator("#folderPickerPathInput").fill(path)
    page.locator("#folderPickerPathInput").press("Enter")
    expect(page.locator("#folderPickerSelectedPath")).to_have_text(path)


def _wizard_mocks(page: Page) -> None:
    mock_plex_libraries(page)
    capture_settings_save(page)
    mock_setup_status(page, complete=False)
    mock_validate_plex_config_folder(page, valid=True)


@pytest.mark.e2e
class TestFolderPicker:
    def test_picker_opens_at_the_path_in_the_field(self, wizard_page: Page, app_url_wizard: str) -> None:
        _wizard_mocks(wizard_page)
        # Echo mode: the box shows whatever path the picker asked for.
        mock_browse_directories(wizard_page)
        queries = _browse_queries(wizard_page)
        _open_picker_via_wizard(wizard_page, app_url_wizard, start="/config")

        expect(wizard_page.locator("#folderPickerPathInput")).to_have_value("/config")
        assert [q["path"] for q in queries] == [["/config"]]

    def test_typing_and_enter_navigates(self, wizard_page: Page, app_url_wizard: str) -> None:
        _wizard_mocks(wizard_page)
        mock_browse_directories(wizard_page)
        _open_picker_via_wizard(wizard_page, app_url_wizard)
        queries = _browse_queries(wizard_page)

        _go_to(wizard_page, "/data")
        assert [q["path"] for q in queries] == [["/data"]]

    def test_up_button_disabled_at_root(self, wizard_page: Page, app_url_wizard: str) -> None:
        _wizard_mocks(wizard_page)
        mock_browse_directories(wizard_page)
        _open_picker_via_wizard(wizard_page, app_url_wizard)

        _go_to(wizard_page, "/")
        expect(wizard_page.locator("#folderPickerUpBtn")).to_be_disabled()

    def test_clicking_folder_row_drills_in(self, wizard_page: Page, app_url_wizard: str) -> None:
        _wizard_mocks(wizard_page)
        mock_browse_directories(wizard_page)
        _open_picker_via_wizard(wizard_page, app_url_wizard)

        _go_to(wizard_page, "/")
        wizard_page.locator("#folderPickerList button").first.click()
        expect(wizard_page.locator("#folderPickerSelectedPath")).to_have_text("/data")
        expect(wizard_page.locator("#folderPickerPathInput")).to_have_value("/data")

    def test_up_and_breadcrumb_go_to_a_parent_folder(self, wizard_page: Page, app_url_wizard: str) -> None:
        _wizard_mocks(wizard_page)
        mock_browse_directories(wizard_page)
        _open_picker_via_wizard(wizard_page, app_url_wizard, start="/a/b/c")
        selected = wizard_page.locator("#folderPickerSelectedPath")
        expect(selected).to_have_text("/a/b/c")
        queries = _browse_queries(wizard_page)

        wizard_page.locator("#folderPickerUpBtn").click()
        expect(selected).to_have_text("/a/b")
        wizard_page.locator("#folderPickerBreadcrumb").get_by_role("link", name="a", exact=True).click()
        expect(selected).to_have_text("/a")
        assert [q["path"] for q in queries] == [["/a/b"], ["/a"]]

    def test_show_hidden_asks_for_hidden_folders(self, wizard_page: Page, app_url_wizard: str) -> None:
        _wizard_mocks(wizard_page)
        mock_browse_directories(wizard_page)
        queries = _browse_queries(wizard_page)
        _open_picker_via_wizard(wizard_page, app_url_wizard)
        expect(wizard_page.locator("#folderPickerList button")).to_have_count(3)
        assert "show_hidden" not in queries[-1]

        with wizard_page.expect_request(lambda r: "/api/system/browse" in r.url and "show_hidden=1" in r.url):
            wizard_page.locator("#folderPickerShowHidden").check()

    def test_a_folder_that_cannot_be_read_says_why_and_keeps_the_typed_path(
        self, wizard_page: Page, app_url_wizard: str
    ) -> None:
        _wizard_mocks(wizard_page)
        mock_browse_directories(wizard_page)
        wizard_page.route(
            "**/api/system/browse?path=%2Fnope",
            lambda route: _fulfill_json(
                route, {"path": "/nope", "parent": None, "entries": [], "error": "Folder not found"}, status=404
            ),
        )
        _open_picker_via_wizard(wizard_page, app_url_wizard)

        wizard_page.locator("#folderPickerPathInput").fill("/nope")
        wizard_page.locator("#folderPickerPathInput").press("Enter")
        expect(wizard_page.locator("#folderPickerError")).to_have_text("Folder not found")
        expect(wizard_page.locator("#folderPickerPathInput")).to_have_value("/nope")

    def test_pick_button_closes_modal_and_populates_input(self, wizard_page: Page, app_url_wizard: str) -> None:
        _wizard_mocks(wizard_page)
        mock_browse_directories(wizard_page)
        _open_picker_via_wizard(wizard_page, app_url_wizard)
        _go_to(wizard_page, "/data")

        wizard_page.locator("#folderPickerConfirmBtn").click()
        # Modal hides.
        expect(wizard_page.locator("#folderPickerModal")).to_be_hidden(timeout=2000)
        # Source input gets the picked path.
        expect(wizard_page.locator("#wizardPlexConfigFolder")).to_have_value("/data")

    def test_files_and_folders_ticked_in_different_folders_are_all_added(self, authed_page: Page, app_url: str) -> None:
        mock_dashboard_defaults(authed_page)
        mock_browse_directories(
            authed_page,
            tree={
                "/": [{"name": "media", "path": "/media", "is_dir": True}],
                "/media": [
                    {"name": "tv", "path": "/media/tv", "is_dir": True},
                    {"name": "Film.mkv", "path": "/media/Film.mkv", "is_dir": False},
                ],
                "/media/tv": [{"name": "Show", "path": "/media/tv/Show", "is_dir": True}],
            },
        )
        writes = capture_posts(authed_page, "**/api/jobs/manual", {"id": "job-1", "status": "pending"})
        queries = _browse_queries(authed_page)
        authed_page.goto(f"{app_url}/")
        authed_page.get_by_role("button", name="Process a file or folder", exact=True).click()
        watch_modal_shown(authed_page, "folderPickerModal")
        authed_page.locator("#manualBrowseBtn").click()
        expect_modal_shown(authed_page, "folderPickerModal")

        rows = authed_page.locator("#folderPickerList")
        rows.get_by_text("media", exact=True).click()
        rows.get_by_role("checkbox", name="Select Film.mkv").check()
        rows.get_by_text("tv", exact=True).click()
        rows.get_by_role("checkbox", name="Select Show").check()
        expect(authed_page.locator("#folderPickerSelectedPath")).to_have_text("2 items selected")
        authed_page.locator("#folderPickerConfirmBtn").click()
        expect(authed_page.locator("#folderPickerModal")).to_be_hidden()

        chips = authed_page.locator("#manualChips .manual-chip")
        expect(chips.locator("b")).to_have_text(["Film.mkv", "Show"])
        assert [q.get("include_files") for q in queries] == [["1"]] * 3
        authed_page.locator("#manualStartButton").click()
        expect(authed_page.locator("#manualTriggerModal")).to_be_hidden()
        assert [body["file_paths"] for body in writes] == [["/media/Film.mkv", "/media/tv/Show"]]

    def test_a_start_folder_that_will_not_open_leaves_nothing_to_pick(
        self, wizard_page: Page, app_url_wizard: str
    ) -> None:
        _wizard_mocks(wizard_page)
        mock_browse_directories(wizard_page)
        wizard_page.route(
            "**/api/system/browse?path=%2Fnope",
            lambda route: _fulfill_json(route, {"error": "Folder not found"}, status=404),
        )
        _open_picker_via_wizard(wizard_page, app_url_wizard, start="/nope")

        expect(wizard_page.locator("#folderPickerError")).to_have_text("Folder not found")
        expect(wizard_page.locator("#folderPickerSelectedPath")).to_have_text("—")
        expect(wizard_page.locator("#folderPickerConfirmBtn")).to_be_disabled()
        expect(wizard_page.locator("#folderPickerPathInput")).to_have_value("/nope")

    def test_a_folder_opens_from_the_keyboard_when_files_can_be_picked(self, authed_page: Page, app_url: str) -> None:
        mock_dashboard_defaults(authed_page)
        mock_browse_directories(
            authed_page,
            tree={
                "/": [{"name": "media", "path": "/media", "is_dir": True}],
                "/media": [{"name": "Film.mkv", "path": "/media/Film.mkv", "is_dir": False}],
            },
        )
        authed_page.goto(f"{app_url}/")
        authed_page.get_by_role("button", name="Process a file or folder", exact=True).click()
        watch_modal_shown(authed_page, "folderPickerModal")
        authed_page.locator("#manualBrowseBtn").click()
        expect_modal_shown(authed_page, "folderPickerModal")

        authed_page.locator("#folderPickerList button", has_text="media").press("Enter")

        expect(authed_page.locator("#folderPickerSelectedPath")).to_have_text("/media")
        expect(authed_page.locator("#folderPickerList").get_by_text("Film.mkv")).to_be_visible()
        # The pressed row is gone; the keyboard is still inside the picker.
        authed_page.keyboard.press("Escape")
        expect(authed_page.locator("#folderPickerModal")).to_be_hidden()
