"""E2E tests for wizard step 3: Plex config folder + path mappings.

Regressions covered:

* `#wizardPlexConfigFolder` validates inline (regression for the
  duplicate-id bug where validation silently no-op'd).
* Browse button opens the folder picker modal.
* "Add another mapping" appends a row with Browse + validation hooks.
* Path-mapping local input validates against `/api/settings/validate-local-path`.
"""

from __future__ import annotations

import json

import pytest
from playwright.sync_api import Page, Route, expect

from ._helpers import (
    add_emby_server,
    drive_wizard_to,
    expect_modal_shown,
    expect_wizard_step,
    settle,
    wait_until,
    watch_modal_shown,
)
from ._mocks import (
    _fulfill_json,
    capture_servers_save,
    capture_settings_save,
    checked_file,
    mock_browse_directories,
    mock_check_files,
    mock_settings_get,
    mock_validate_local_path,
    mock_validate_plex_config_folder,
    mock_wizard,
)
from .conftest import accept_app_confirm


@pytest.mark.e2e
class TestPlexConfigFolderValidation:
    def test_typing_a_bad_path_paints_is_invalid_with_error(self, wizard_page: Page, app_url_wizard: str) -> None:
        mock_wizard(wizard_page)
        asked = mock_validate_plex_config_folder(wizard_page, valid_paths={"/plex"}, error="Folder not found")
        drive_wizard_to(wizard_page, app_url_wizard, 3)
        cfg = wizard_page.locator("#wizardPlexConfigFolder")
        expect(cfg).to_have_class("form-control is-valid")

        cfg.fill("/nope")
        expect(cfg).to_have_class("form-control is-invalid")
        assert "/nope" in asked, asked
        # The error message lands in the sibling .invalid-feedback.
        feedback = cfg.locator("..").locator(".invalid-feedback")
        expect(feedback).to_contain_text("Folder not found")

    def test_typing_a_good_path_paints_is_valid(self, wizard_page: Page, app_url_wizard: str) -> None:
        mock_wizard(wizard_page)
        asked = mock_validate_plex_config_folder(wizard_page, valid_paths={"/config/plex"})
        drive_wizard_to(wizard_page, app_url_wizard, 3)
        cfg = wizard_page.locator("#wizardPlexConfigFolder")
        expect(cfg).to_have_class("form-control is-invalid")

        cfg.fill("/config/plex")
        expect(cfg).to_have_class("form-control is-valid")
        assert "/config/plex" in asked, asked

    def test_a_saved_folder_is_checked_once_on_arrival(self, wizard_page: Page, app_url_wizard: str) -> None:
        mock_wizard(wizard_page)
        asked = mock_validate_plex_config_folder(wizard_page, valid_paths={"/config/plex"})
        mock_settings_get(wizard_page, settings={"plex_config_folder": "/config/plex", "gpu_config": []})
        drive_wizard_to(wizard_page, app_url_wizard, 3)

        expect(wizard_page.locator("#wizardPlexConfigFolder")).to_have_class("form-control is-valid")
        # Past the field's typing debounce, so a second check would have been sent by now.
        wizard_page.wait_for_timeout(600)
        settle(wizard_page)

        assert asked == ["/config/plex"]

    def test_next_asks_before_saving_a_folder_marked_wrong(self, wizard_page: Page, app_url_wizard: str) -> None:
        mock_wizard(wizard_page)
        mock_validate_plex_config_folder(wizard_page, valid=False, error="Folder not found")
        drive_wizard_to(wizard_page, app_url_wizard, 3)
        saved = capture_settings_save(wizard_page)
        dialog = wizard_page.locator("#appConfirmModal")

        wizard_page.locator("#step3Next").click()

        expect(dialog).to_contain_text("Folder not found. Jobs won't start until this folder is right.")
        _close_dialog_with(wizard_page, "#appConfirmModalCancelBtn")
        expect(wizard_page.locator('[data-step="3"].setup-step')).to_be_visible()
        expect(wizard_page.locator("#step3Next")).to_be_enabled()
        assert saved == []

        wizard_page.locator("#step3Next").click()
        accept_app_confirm(wizard_page)

        expect(wizard_page.locator('[data-step="4"].setup-step')).to_be_visible()
        assert [body["plex_config_folder"] for body in saved] == ["/plex"]


@pytest.mark.e2e
class TestPathMappingRows:
    def test_browse_button_opens_folder_picker(self, wizard_page: Page, app_url_wizard: str) -> None:
        mock_wizard(wizard_page)
        mock_browse_directories(wizard_page)
        drive_wizard_to(wizard_page, app_url_wizard, 3)

        wizard_page.locator("#wizardPlexConfigFolderBrowseBtn").click()
        # folder_picker.js lazily injects #folderPickerModal on first open.
        expect(wizard_page.locator("#folderPickerModal")).to_be_visible(timeout=2000)

    def test_add_mapping_row_appends_row_with_browse_and_feedback(self, wizard_page: Page, app_url_wizard: str) -> None:
        mock_wizard(wizard_page)
        drive_wizard_to(wizard_page, app_url_wizard, 3)

        # Step 3 entry calls settingsManager.get() which renders one default
        # empty row. Wait for that to render before counting.
        # Mappings live under the collapsed "Advanced" section when none are saved.
        wizard_page.locator("#setupAdvancedDetails > summary").click()
        first_row = wizard_page.locator("#setupPathMappingsContainer .pm-row").first
        expect(first_row).to_be_visible(timeout=2000)
        rows_before = wizard_page.locator("#setupPathMappingsContainer .pm-row").count()
        wizard_page.locator("#setupAddPathMappingBtn").click()
        rows_after = wizard_page.locator("#setupPathMappingsContainer .pm-row").count()
        assert rows_after == rows_before + 1
        # Newest row has the browse button + feedback divs.
        last_row = wizard_page.locator("#setupPathMappingsContainer .pm-row").last
        expect(last_row.locator(".pm-browse")).to_be_visible()
        expect(last_row.locator(".invalid-feedback")).to_be_attached()
        expect(last_row.locator(".valid-feedback")).to_be_attached()

    def test_removing_the_only_row_empties_it_and_next_saves_no_mapping(
        self, wizard_page: Page, app_url_wizard: str
    ) -> None:
        mock_wizard(wizard_page)
        mock_validate_local_path(wizard_page, exists=True)
        mock_settings_get(
            wizard_page, settings={"path_mappings": [{"plex_prefix": "/a", "local_prefix": "/b"}], "gpu_config": []}
        )
        saved = capture_settings_save(wizard_page)
        drive_wizard_to(wizard_page, app_url_wizard, 3)
        rows = wizard_page.locator("#setupPathMappingsContainer .pm-row")
        # A saved mapping opens Advanced by itself. Clicking the summary before it loads would close it again.
        expect(rows.first.get_by_label("Path on the server")).to_have_value("/a")

        rows.first.get_by_role("button", name="Remove mapping").click()

        expect(rows).to_have_count(1)
        expect(rows.first.get_by_label("Path on the server")).to_have_value("")
        wizard_page.locator("#wizardPlexConfigFolder").fill("/plex")
        wizard_page.locator("#step3Next").click()
        expect(wizard_page.locator('[data-step="4"].setup-step')).to_be_visible()
        assert saved[-1]["path_mappings"] == []

    def test_half_filled_row_is_marked_and_saved_as_typed(self, wizard_page: Page, app_url_wizard: str) -> None:
        saves = mock_wizard(wizard_page).settings_saved
        drive_wizard_to(wizard_page, app_url_wizard, 3)
        wizard_page.locator("#setupAdvancedDetails > summary").click()
        row = wizard_page.locator("#setupPathMappingsContainer .pm-row").first
        expect(row.locator(".pm-half")).to_be_hidden()

        row.get_by_label("Path on the server").fill("/data")

        expect(row.locator(".pm-half")).to_be_visible()
        with wizard_page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/api/settings")):
            wizard_page.locator("#step3Next").click()
        assert [(m["remote_prefix"], m["local_prefix"]) for m in saves[-1]["path_mappings"]] == [("/data", "")]

    def test_removing_the_only_mapping_row_leaves_a_blank_one(self, wizard_page: Page, app_url_wizard: str) -> None:
        mock_wizard(wizard_page)
        drive_wizard_to(wizard_page, app_url_wizard, 3)
        wizard_page.locator("#setupAdvancedDetails > summary").click()
        rows = wizard_page.locator("#setupPathMappingsContainer .pm-row")
        rows.first.get_by_label("Path on the server").fill("/data")

        rows.first.get_by_role("button", name="Remove mapping").click()

        expect(rows).to_have_count(1)
        expect(rows.first.get_by_label("Path on the server")).to_have_value("")

    def test_local_path_invalid_paints_red(self, wizard_page: Page, app_url_wizard: str) -> None:
        mock_wizard(wizard_page)
        mock_validate_local_path(wizard_page, exists=False, error="Directory not found")
        drive_wizard_to(wizard_page, app_url_wizard, 3)

        wizard_page.locator("#setupAdvancedDetails > summary").click()
        local_input = wizard_page.locator("#setupPathMappingsContainer .pm-row .pm-local").first
        local_input.fill("/nope/not/here")
        expect(local_input).to_have_class("form-control form-control-sm pm-local is-invalid")


@pytest.mark.e2e
class TestPathMappingPrefixKeys:
    @pytest.mark.parametrize(
        "saved_row",
        [
            pytest.param({"remote_prefix": "/media/current"}, id="remote_prefix_only"),
            pytest.param({"plex_prefix": "/media/current"}, id="plex_prefix_only"),
            pytest.param({"remote_prefix": "/media/current", "plex_prefix": "/media/stale"}, id="both_remote_wins"),
        ],
    )
    def test_saved_row_shows_remote_prefix_and_next_saves_edit_to_both_keys(
        self, wizard_page: Page, app_url_wizard: str, saved_row: dict
    ) -> None:
        """Step 3 renders the saved Plex rows raw and shows ``remote_prefix``, else legacy ``plex_prefix``.

        Reading only ``plex_prefix`` showed the stale value (or a blank box for a
        ``remote_prefix``-only row, which Next then dropped).
        """
        mock_wizard(wizard_page)
        mock_validate_local_path(wizard_page, exists=True)
        posted: list[dict] = []

        def settings_handler(route: Route) -> None:
            if route.request.method == "GET":
                body = {
                    "path_mappings": [{**saved_row, "local_prefix": "/tmp"}],
                    "exclude_paths": [],
                    "media_servers": [],
                }
            else:
                posted.append(route.request.post_data_json or {})
                body = {"success": True}
            route.fulfill(status=200, content_type="application/json", body=json.dumps(body))

        wizard_page.route("**/api/settings", settings_handler)
        drive_wizard_to(wizard_page, app_url_wizard, 3)

        remote_input = wizard_page.locator("#setupPathMappingsContainer .pm-row .pm-remote").first
        expect(remote_input).to_have_value("/media/current", timeout=5000)

        remote_input.fill("/media/edited")
        wizard_page.locator("#wizardPlexConfigFolder").fill("/plex")
        wizard_page.locator("#step3Next").click()
        expect(wizard_page.locator('div.setup-step[data-step="4"]')).to_have_class("setup-step active", timeout=5000)

        saved = [body for body in posted if "path_mappings" in body]
        assert len(saved) == 1, posted
        assert saved[0]["path_mappings"] == [
            {
                "remote_prefix": "/media/edited",
                "plex_prefix": "/media/edited",
                "local_prefix": "/tmp",
                "webhook_prefixes": [],
            }
        ]


def _close_dialog_with(page: Page, button: str) -> None:
    # Bootstrap ignores a close asked for while the dialog is still fading in.
    page.wait_for_function(
        "() => !bootstrap.Modal.getInstance(document.getElementById('appConfirmModal'))._isTransitioning"
    )
    page.locator(button).click()
    expect(page.locator("#appConfirmModal")).to_be_hidden()


@pytest.mark.e2e
class TestFileCheck:
    @pytest.mark.parametrize(
        ("file", "tone", "says"),
        [
            (checked_file(), "ok", "This app can open /media/Movies/Film (2024).mkv."),
            (checked_file(status="read_only", reason="The folder is read-only."), "bad", "can't save previews"),
            (checked_file(status="unreadable", reason="Permission denied."), "bad", "can't open its files"),
            (
                checked_file(status="not_found", server_path="/data/a.mkv", local_path="/media/a.mkv"),
                "bad",
                "Home Plex says /data/a.mkv. This app looked for /media/a.mkv.",
            ),
            (checked_file(status="not_found"), "bad", "Nothing is at /media/Movies/Film (2024).mkv"),
            (checked_file(status="empty"), "none", "No videos in this library yet."),
            (checked_file(status="unlisted", reason="Plex timed out."), "bad", "couldn't list its files"),
        ],
        ids=["ok", "read_only", "unreadable", "not_found-mapped", "not_found", "empty", "unlisted"],
    )
    def test_each_status_draws_its_row(
        self, wizard_page: Page, app_url_wizard: str, file: dict, tone: str, says: str
    ) -> None:
        mock_wizard(wizard_page)
        mock_check_files(wizard_page, [file])

        drive_wizard_to(wizard_page, app_url_wizard, 3)

        row = wizard_page.locator("#fileCheckRows li")
        expect(row).to_have_attribute("data-tone", tone)
        expect(row).to_contain_text(says.replace("Home Plex", "Plex"))
        if file["reason"]:
            expect(row).to_contain_text(file["reason"])

    def test_missing_files_without_a_suggestion_ask_for_a_mount(self, wizard_page: Page, app_url_wizard: str) -> None:
        mock_wizard(wizard_page)
        mock_check_files(wizard_page, [checked_file(status="not_found")])

        drive_wizard_to(wizard_page, app_url_wizard, 3)

        expect(wizard_page.locator("#fileCheckFix")).to_contain_text("This app can't see your media")

    def test_use_this_mapping_corrects_the_row_and_checks_again(self, wizard_page: Page, app_url_wizard: str) -> None:
        mock_wizard(wizard_page)
        mock_validate_local_path(wizard_page, exists=True)
        mock_settings_get(
            wizard_page,
            settings={"path_mappings": [{"remote_prefix": "/data", "local_prefix": "/wrong"}], "gpu_config": []},
        )
        files = [checked_file(status="not_found")]
        suggested = [{"remote_prefix": "/data", "local_prefix": "/media"}]
        asked = mock_check_files(wizard_page, files, suggested)
        drive_wizard_to(wizard_page, app_url_wizard, 3)
        use = wizard_page.get_by_role("button", name="Use this mapping")
        expect(use).to_be_visible()
        files[0] = checked_file()
        suggested.clear()

        use.click()

        expect(wizard_page.locator("#fileCheckRows li")).to_have_attribute("data-tone", "ok")
        expect(wizard_page.locator("#fileCheckFix")).to_be_hidden()
        expect(wizard_page.locator(".pm-local")).to_have_value("/media")
        assert [[(m["remote_prefix"], m["local_prefix"]) for m in body["path_mappings"]] for body in asked] == [
            [("/data", "/wrong")],
            [("/data", "/media")],
        ]

    def test_unticking_a_library_checks_the_others_again(self, wizard_page: Page, app_url_wizard: str) -> None:
        mocks = mock_wizard(wizard_page)
        capture_servers_save(wizard_page, vendor="emby")
        add_emby_server(wizard_page, app_url_wizard)
        cards = wizard_page.locator("#step3LibraryGrid .library-card")
        expect(cards).to_have_count(2)
        expect(wizard_page.locator("#fileCheckRows li")).to_have_count(1)

        with wizard_page.expect_response("**/check-files"):
            cards.first.click()

        assert [body["library_ids"] for body in mocks.files_checked] == [["1", "2"], ["2"]]
        cards.last.click()
        expect(wizard_page.locator("#step3Next")).to_be_disabled()

    def test_the_folder_further_in_is_taken(self, wizard_page: Page, app_url_wizard: str) -> None:
        mocks = mock_wizard(wizard_page)
        inner = "/plex/Library/Plex Media Server"

        def validate(route: Route) -> None:
            right = route.request.post_data_json["path"] == inner
            _fulfill_json(
                route,
                {
                    "exists": True,
                    "valid_plex_structure": right,
                    "writable": right,
                    "error": None if right else "Not the Plex config folder",
                    **({} if right else {"suggested_folder": inner}),
                },
            )

        wizard_page.route("**/api/settings/validate-plex-config-folder", validate)
        drive_wizard_to(wizard_page, app_url_wizard, 3)
        folder = wizard_page.locator("#wizardPlexConfigFolder")
        expect(folder).to_have_value(inner)
        expect(folder).to_have_class("form-control is-valid")

        wizard_page.locator("#step3Next").click()

        expect_wizard_step(wizard_page, 4)
        assert [b["plex_config_folder"] for b in mocks.settings_saved if "plex_config_folder" in b] == [inner]

    def test_next_asks_once_about_files_it_cannot_use(self, wizard_page: Page, app_url_wizard: str) -> None:
        mocks = mock_wizard(wizard_page)
        mock_check_files(wizard_page, [checked_file(status="unreadable", reason="Permission denied.")])
        drive_wizard_to(wizard_page, app_url_wizard, 3)

        wizard_page.locator("#step3Next").click()

        dialog = wizard_page.locator("#appConfirmModal")
        expect(dialog).to_contain_text("Check the paths")
        expect(dialog).to_contain_text("This app can't use the files of Movies yet, so they get no previews.")
        _close_dialog_with(wizard_page, "#appConfirmModalCancelBtn")
        expect_wizard_step(wizard_page, 3)
        assert not [b for b in mocks.settings_saved if "plex_config_folder" in b]

        wizard_page.locator("#step3Next").click()
        accept_app_confirm(wizard_page)

        expect_wizard_step(wizard_page, 4)

    def test_a_check_that_fails_is_said_and_asked_about(self, wizard_page: Page, app_url_wizard: str) -> None:
        mock_wizard(wizard_page)
        wizard_page.route(
            "**/api/servers/*/check-files",
            lambda route: _fulfill_json(route, {"error": "Plex timed out"}, status=502),
        )
        drive_wizard_to(wizard_page, app_url_wizard, 3)
        expect(wizard_page.locator("#fileCheckStatus")).to_have_text("Couldn't check your files: Plex timed out")

        wizard_page.locator("#step3Next").click()

        expect(wizard_page.locator("#appConfirmModal")).to_contain_text("Couldn't check your files: Plex timed out.")


@pytest.mark.e2e
class TestMappingEditsCheckAgain:
    def test_typing_a_mapping_checks_again_by_itself(self, wizard_page: Page, app_url_wizard: str) -> None:
        mocks = mock_wizard(wizard_page)
        mock_validate_local_path(wizard_page, exists=True)
        drive_wizard_to(wizard_page, app_url_wizard, 3)
        expect(wizard_page.locator("#fileCheckRows li")).to_have_count(1)
        wizard_page.locator("#setupAdvancedDetails > summary").click()

        with wizard_page.expect_response("**/check-files"):
            wizard_page.locator(".pm-remote").fill("/data")

        assert [m["remote_prefix"] for m in mocks.files_checked[-1]["path_mappings"]] == ["/data"]

    def test_next_right_after_typing_checks_what_was_typed(self, wizard_page: Page, app_url_wizard: str) -> None:
        mocks = mock_wizard(wizard_page)
        mock_validate_local_path(wizard_page, exists=True)
        drive_wizard_to(wizard_page, app_url_wizard, 3)
        expect(wizard_page.locator("#fileCheckRows li")).to_have_count(1)

        # One task in the page, so the wait for typing to stop can't have run out.
        wizard_page.evaluate(
            """() => {
                const input = document.querySelector('#setupPathMappingsContainer .pm-remote');
                input.value = '/data';
                input.dispatchEvent(new Event('input', { bubbles: true }));
                document.getElementById('step3Next').click();
            }"""
        )

        expect_wizard_step(wizard_page, 4)
        assert [m["remote_prefix"] for m in mocks.files_checked[-1]["path_mappings"]] == ["/data"]

    def test_a_folder_picked_with_browse_checks_again(self, wizard_page: Page, app_url_wizard: str) -> None:
        mocks = mock_wizard(wizard_page)
        mock_validate_local_path(wizard_page, exists=True)
        mock_browse_directories(wizard_page)
        drive_wizard_to(wizard_page, app_url_wizard, 3)
        expect(wizard_page.locator("#fileCheckRows li")).to_have_count(1)
        wizard_page.locator("#setupAdvancedDetails > summary").click()
        watch_modal_shown(wizard_page, "folderPickerModal")
        wizard_page.locator("#setupPathMappingsContainer .pm-browse").click()
        expect_modal_shown(wizard_page, "folderPickerModal")
        wizard_page.locator("#folderPickerPathInput").fill("/media")
        wizard_page.locator("#folderPickerGoBtn").click()
        expect(wizard_page.locator("#folderPickerSelectedPath")).to_have_text("/media")

        with wizard_page.expect_response("**/check-files"):
            wizard_page.locator("#folderPickerConfirmBtn").click()

        assert [m["local_prefix"] for m in mocks.files_checked[-1]["path_mappings"]] == ["/media"]


@pytest.mark.e2e
class TestSuggestedMappings:
    def test_copies_of_a_library_are_offered_one_at_a_time(self, wizard_page: Page, app_url_wizard: str) -> None:
        mock_wizard(wizard_page)
        mock_validate_local_path(wizard_page, exists=True)
        suggested = [{"remote_prefix": "/data", "local_prefix": local} for local in ("/media", "/backup")]
        asked = mock_check_files(wizard_page, [checked_file(status="not_found")], suggested)
        drive_wizard_to(wizard_page, app_url_wizard, 3)
        boxes = wizard_page.locator("#fileCheckFix li")
        expect(boxes).to_have_count(2)
        expect(boxes.locator("b")).to_have_text(["Is this the folder Plex uses?"] * 2)

        with wizard_page.expect_response("**/check-files"):
            boxes.last.get_by_role("button", name="Use this mapping").click()

        assert [(m["remote_prefix"], m["local_prefix"]) for m in asked[-1]["path_mappings"]] == [("/data", "/backup")]
        expect(wizard_page.locator(".pm-local")).to_have_value("/backup")

    def test_a_mapping_that_works_stays_beside_a_new_one_for_the_same_folder(
        self, wizard_page: Page, app_url_wizard: str
    ) -> None:
        """One server folder over two disks: correcting the first row would lose the library it finds."""
        mock_wizard(wizard_page)
        mock_validate_local_path(wizard_page, exists=True)
        mock_settings_get(
            wizard_page,
            settings={"path_mappings": [{"remote_prefix": "/data", "local_prefix": "/disk1/"}], "gpu_config": []},
        )
        files = [checked_file(local_path="/disk1/movies/a.mkv"), checked_file("TV", status="not_found")]
        asked = mock_check_files(wizard_page, files, [{"remote_prefix": "/data", "local_prefix": "/disk2"}])
        drive_wizard_to(wizard_page, app_url_wizard, 3)

        with wizard_page.expect_response("**/check-files"):
            wizard_page.get_by_role("button", name="Use this mapping").click()

        assert [(m["remote_prefix"], m["local_prefix"]) for m in asked[-1]["path_mappings"]] == [
            ("/data", "/disk2"),
            ("/data", "/disk1/"),
        ]

    def test_different_server_folders_are_used_together(self, wizard_page: Page, app_url_wizard: str) -> None:
        mock_wizard(wizard_page)
        mock_validate_local_path(wizard_page, exists=True)
        suggested = [
            {"remote_prefix": "/films", "local_prefix": "/media/films"},
            {"remote_prefix": "/shows", "local_prefix": "/media/shows"},
        ]
        asked = mock_check_files(wizard_page, [checked_file(status="not_found")], suggested)
        drive_wizard_to(wizard_page, app_url_wizard, 3)
        boxes = wizard_page.locator("#fileCheckFix li")
        expect(boxes).to_have_count(1)

        with wizard_page.expect_response("**/check-files"):
            boxes.get_by_role("button", name="Use these mappings").click()

        assert sorted((m["remote_prefix"], m["local_prefix"]) for m in asked[-1]["path_mappings"]) == [
            ("/films", "/media/films"),
            ("/shows", "/media/shows"),
        ]


def _libraries(route: Route, *names: str) -> None:
    libraries = [{"id": name, "name": name, "remote_paths": [f"/{name}"], "enabled": True} for name in names]
    _fulfill_json(route, {"libraries": libraries})


@pytest.mark.e2e
class TestReadingANewServersLibraries:
    def test_a_failed_read_is_asked_about_and_check_again_reads_them(
        self, wizard_page: Page, app_url_wizard: str
    ) -> None:
        mock_wizard(wizard_page)
        capture_servers_save(wizard_page, vendor="emby")
        mock_check_files(wizard_page, [])
        refresh = "**/api/servers/*/refresh-libraries"
        wizard_page.route(refresh, lambda route: _fulfill_json(route, {"error": "Emby timed out"}, status=502))
        add_emby_server(wizard_page, app_url_wizard)
        expect(wizard_page.locator("#setupResumeNotice")).to_contain_text(
            "Couldn't read the libraries of Emby Test: Emby timed out"
        )

        wizard_page.locator("#step3Next").click()
        expect(wizard_page.locator("#appConfirmModal")).to_contain_text(
            "This server has no libraries to make previews for yet."
        )
        _close_dialog_with(wizard_page, "#appConfirmModalCancelBtn")
        wizard_page.route(refresh, lambda route: _libraries(route, "Films"))
        wizard_page.locator("#fileCheckAgain").click()

        expect(wizard_page.locator("#step3LibraryGrid .library-card strong")).to_have_text(["Films"])

    def test_an_answer_that_arrives_after_back_is_dropped(self, wizard_page: Page, app_url_wizard: str) -> None:
        mocks = mock_wizard(wizard_page)
        capture_servers_save(wizard_page, vendor="emby")
        held: list[Route] = []
        wizard_page.route("**/api/servers/srv-test-1/refresh-libraries", lambda route: held.append(route))
        add_emby_server(wizard_page, app_url_wizard)
        wait_until(wizard_page, lambda: held)
        wizard_page.locator("#step3Back").click()

        other = {"id": "B films", "name": "B films", "remote_paths": ["/b"], "enabled": True}
        capture_servers_save(wizard_page, vendor="jellyfin", server_id="srv-b", extra_response={"libraries": [other]})
        patched: list[dict] = []

        def record(route: Route) -> None:
            if route.request.method == "PATCH":
                patched.append(route.request.post_data_json)
            route.fallback()

        wizard_page.route("**/api/servers/srv-b", record)
        wizard_page.locator('.wizard-vendor-btn[data-vendor="jellyfin"]').click()
        wizard_page.locator("#serverUrl").fill("http://jellyfin.local:8096")
        wizard_page.locator('label[for="auth-key"]').click()
        wizard_page.locator("#authApiKey").fill("key")
        wizard_page.locator("#step-connect-test").click()
        wizard_page.locator("#step-result-save").click()
        expect_wizard_step(wizard_page, 3)
        cards = wizard_page.locator("#step3LibraryGrid .library-card strong")
        expect(cards).to_have_text(["B films"])

        with wizard_page.expect_response("**/srv-test-1/refresh-libraries"):
            _libraries(held[0], "A films")
        settle(wizard_page)

        expect(cards).to_have_text(["B films"])
        wizard_page.locator("#step3Next").click()
        expect_wizard_step(wizard_page, 4)
        assert [[lib["id"] for lib in body["libraries"]] for body in patched] == [["B films"]]
        assert {body["server_id"] for body in mocks.files_checked} == {"srv-b"}
