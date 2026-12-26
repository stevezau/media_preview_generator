"""E2E: the Inspector's Reset menu (use this app's markers, remove a server's markers, clear the answer, delete
preview).

Each entry asks first (``appConfirm``), then sends one request whose body is asserted, and the page reads the file
again. Which entries show depends on the file: checked or not, which Plex servers show markers of their own, and
whether a preview exists.
"""

from __future__ import annotations

import pytest
from playwright.sync_api import Page, expect

from . import _inspector_fixtures as fx
from ._helpers import expect_modal_shown, watch_modal_shown
from .conftest import accept_app_confirm

USE_OURS = "/api/markers/item/use-ours"
FORGET = "/api/markers/item/forget"
REMOVE = "/api/markers/item/remove-server-markers"
DELETE = "/api/inspector/delete-preview"


def _open_menu(page: Page) -> None:
    page.locator("#inspReset").click()
    expect(page.locator("#inspReset + .dropdown-menu")).to_be_visible()


def _plex_own_episode() -> fx.InspectorApi:
    """The checked episode with Plex showing a credits marker nobody sent."""
    api = fx.InspectorApi()
    file, item = fx.checked_episode()
    item["servers"][0]["current"][1]["ours"] = False
    api.add(file, item, fx.default_kinds(fx.EPISODE))
    return api


@pytest.mark.e2e
class TestWhatTheMenuOffers:
    def test_a_checked_file_with_servers_own_markers_and_a_preview_has_every_entry(
        self, authed_page: Page, app_url: str
    ) -> None:
        fx.install(authed_page, _plex_own_episode())
        fx.open_file(authed_page, app_url, fx.EPISODE)
        _open_menu(authed_page)

        expect(authed_page.locator("#inspResetUseOurs")).to_have_text("Use this app's markers for this file")
        expect(authed_page.locator("#inspResetRemove-plex-1")).to_have_text("Remove Plex's markers")
        expect(authed_page.locator("#inspResetForget")).to_have_text("Clear what this app found")
        expect(authed_page.locator("#inspResetDelete")).to_have_text("Delete preview")
        fx.screenshot(authed_page, "reset-menu")

    def test_markers_this_app_sent_have_no_remove_entry(self, authed_page: Page, app_url: str) -> None:
        fx.install(authed_page)
        fx.open_file(authed_page, app_url, fx.EPISODE)
        _open_menu(authed_page)

        expect(authed_page.locator("[id^=inspResetRemove-]")).to_have_count(0)
        expect(authed_page.locator("#inspResetUseOurs")).to_be_visible()

    def test_an_unchecked_file_only_offers_what_applies(self, authed_page: Page, app_url: str) -> None:
        fx.install(authed_page)
        fx.open_file(authed_page, app_url, fx.FILM)
        _open_menu(authed_page)

        expect(authed_page.locator("#inspResetUseOurs")).to_have_count(0)
        expect(authed_page.locator("#inspResetForget")).to_have_count(0)
        expect(authed_page.locator("#inspResetRemove-plex-1")).to_be_visible()
        expect(authed_page.locator("#inspResetDelete")).to_be_visible()

    def test_no_entry_that_applies_means_no_menu(self, authed_page: Page, app_url: str) -> None:
        api = fx.InspectorApi()
        file, item = fx.unchecked_film()
        file["previews"], file["preview"] = [], None
        item["servers"][0]["current"] = []
        api.add(file, item)
        fx.install(authed_page, api)
        fx.open_file(authed_page, app_url, fx.FILM)

        expect(authed_page.locator("#inspRedetect")).to_be_visible()
        expect(authed_page.locator("#inspReset")).to_have_count(0)

    def test_the_label_flips_when_the_file_uses_this_apps_markers(self, authed_page: Page, app_url: str) -> None:
        api = fx.InspectorApi()
        file, item = fx.checked_episode()
        item["use_ours"] = True
        api.add(file, item)
        fx.install(authed_page, api)
        fx.open_file(authed_page, app_url, fx.EPISODE)
        _open_menu(authed_page)

        expect(authed_page.locator("#inspResetUseOurs")).to_have_text("Keep the server's markers for this file")

    def test_the_season_view_has_no_menu(self, authed_page: Page, app_url: str) -> None:
        fx.install(authed_page)
        fx.open_file(authed_page, app_url, fx.EPISODE)
        authed_page.locator("#inspScopeSeason").click()
        expect(authed_page.locator("#inspSeason")).to_be_visible()

        expect(authed_page.locator("#inspReset")).to_have_count(0)


@pytest.mark.e2e
class TestAskingFirst:
    def test_cancelling_sends_nothing(self, authed_page: Page, app_url: str) -> None:
        api = fx.install(authed_page, _plex_own_episode())
        fx.open_file(authed_page, app_url, fx.EPISODE)
        _open_menu(authed_page)
        watch_modal_shown(authed_page, "appConfirmModal")
        authed_page.locator("#inspResetForget").click()

        expect(authed_page.locator("#appConfirmModalOkBtn")).to_have_text("Clear")
        expect_modal_shown(authed_page, "appConfirmModal")
        authed_page.locator("#appConfirmModalCancelBtn").click()
        expect(authed_page.locator("#appConfirmModal")).to_be_hidden()

        assert api.resets == []
        assert api.item_requests == [fx.EPISODE]

    @pytest.mark.parametrize(
        ("entry", "button", "words"),
        [
            ("#inspResetUseOurs", "Use this app's markers", "replacing the ones they detected themselves"),
            ("#inspResetRemove-plex-1", "Remove markers", "Delete Plex's own Intro & Credits markers for this file?"),
            ("#inspResetForget", "Clear", "including markers you adjusted or locked"),
            ("#inspResetDelete", "Delete preview", "Delete this file's preview on Plex and Jellyfin?"),
        ],
        ids=["use", "remove", "forget", "delete"],
    )
    def test_each_entry_says_what_it_does_on_its_button(
        self, authed_page: Page, app_url: str, entry: str, button: str, words: str
    ) -> None:
        fx.install(authed_page, _plex_own_episode())
        fx.open_file(authed_page, app_url, fx.EPISODE)
        _open_menu(authed_page)
        authed_page.locator(entry).click()

        expect(authed_page.locator("#appConfirmModalOkBtn")).to_have_text(button)
        expect(authed_page.locator("#appConfirmModalBody")).to_contain_text(words)

    def test_the_keep_text_when_switching_back(self, authed_page: Page, app_url: str) -> None:
        api = fx.InspectorApi()
        file, item = fx.checked_episode()
        item["use_ours"] = True
        api.add(file, item)
        fx.install(authed_page, api)
        fx.open_file(authed_page, app_url, fx.EPISODE)
        _open_menu(authed_page)
        authed_page.locator("#inspResetUseOurs").click()

        expect(authed_page.locator("#appConfirmModalOkBtn")).to_have_text("Keep the server's markers")
        expect(authed_page.locator("#appConfirmModalBody")).to_have_text(
            "Go back to each server's setting for this file? Markers this app already wrote stay until the server "
            "detects its own again, or a job replaces them."
        )


@pytest.mark.e2e
class TestRunning:
    def test_use_ours_sends_the_path_and_on_then_reads_the_file_again(self, authed_page: Page, app_url: str) -> None:
        api = fx.install(authed_page, _plex_own_episode())
        fx.open_file(authed_page, app_url, fx.EPISODE)
        _open_menu(authed_page)
        authed_page.locator("#inspResetUseOurs").click()
        accept_app_confirm(authed_page)

        expect(authed_page.locator("#toastBody")).to_have_text("Pending. This page updates when the job finishes.")
        assert api.resets == [(USE_OURS, {"path": fx.EPISODE, "on": True})]
        expect(authed_page.locator("#inspReset")).to_be_enabled()
        assert api.item_requests == [fx.EPISODE, fx.EPISODE]
        assert api.file_requests == [fx.EPISODE, fx.EPISODE]

    def test_keep_sends_on_false(self, authed_page: Page, app_url: str) -> None:
        api = fx.InspectorApi()
        file, item = fx.checked_episode()
        item["use_ours"] = True
        api.add(file, item)
        api.answers["use_ours"] = (200, {"use_ours": False})
        fx.install(authed_page, api)
        fx.open_file(authed_page, app_url, fx.EPISODE)
        _open_menu(authed_page)
        authed_page.locator("#inspResetUseOurs").click()
        accept_app_confirm(authed_page)

        expect(authed_page.locator("#toastBody")).to_have_text("Each server's own setting applies to this file again.")
        assert api.resets == [(USE_OURS, {"path": fx.EPISODE, "on": False})]

    def test_remove_names_the_server_and_toasts_its_row(self, authed_page: Page, app_url: str) -> None:
        api = fx.install(authed_page, _plex_own_episode())
        fx.open_file(authed_page, app_url, fx.EPISODE)
        _open_menu(authed_page)
        authed_page.locator("#inspResetRemove-plex-1").click()
        accept_app_confirm(authed_page)

        expect(authed_page.locator("#toastTitle")).to_have_text("Plex")
        expect(authed_page.locator("#toastBody")).to_have_text("Removed Plex's own credits markers.")
        assert api.resets == [(REMOVE, {"path": fx.EPISODE, "server_id": "plex-1"})]

    def test_forget_sends_the_path(self, authed_page: Page, app_url: str) -> None:
        api = fx.install(authed_page, _plex_own_episode())
        fx.open_file(authed_page, app_url, fx.EPISODE)
        _open_menu(authed_page)
        authed_page.locator("#inspResetForget").click()
        accept_app_confirm(authed_page)

        expect(authed_page.locator("#toastBody")).to_have_text("Pending. This page updates when the job finishes.")
        assert api.resets == [(FORGET, {"path": fx.EPISODE})]

    def test_delete_preview_toasts_every_row(self, authed_page: Page, app_url: str) -> None:
        api = fx.install(authed_page)
        fx.open_file(authed_page, app_url, fx.EPISODE)
        _open_menu(authed_page)
        authed_page.locator("#inspResetDelete").click()
        accept_app_confirm(authed_page)

        toasts = authed_page.locator(".toast-stacked .toast-body, #toastBody")
        expect(toasts).to_have_text(
            ["Deleted the preview on Plex.", "Jellyfin made this preview itself, so it was left in place."]
        )
        assert api.resets == [(DELETE, {"path": fx.EPISODE})]

    @pytest.mark.parametrize(
        ("entry", "key", "answer", "level"),
        [
            (
                "#inspResetRemove-plex-1",
                "remove_markers",
                (202, {"results": [{"server_name": "Plex", "removed": [], "message": "Nothing to remove."}]}),
                "warning",
            ),
            (
                "#inspResetDelete",
                "delete_preview",
                (200, {"results": [{"server_name": "Plex", "status": "failed", "message": "Couldn't delete it."}]}),
                "danger",
            ),
        ],
        ids=["nothing-removed", "delete-failed"],
    )
    def test_a_reset_that_did_nothing_is_not_reported_as_success(
        self, authed_page: Page, app_url: str, entry: str, key: str, answer: tuple[int, dict], level: str
    ) -> None:
        api = fx.install(authed_page, _plex_own_episode())
        api.answers[key] = answer
        fx.open_file(authed_page, app_url, fx.EPISODE)
        _open_menu(authed_page)
        authed_page.locator(entry).click()
        accept_app_confirm(authed_page)

        expect(authed_page.locator("#toastBody")).to_have_text(answer[1]["results"][0]["message"])
        expect(authed_page.locator("#toastNotification")).to_have_attribute("data-type", level)

    def test_a_refusal_is_a_failure_toast_and_the_menu_works_again(self, authed_page: Page, app_url: str) -> None:
        api = fx.install(authed_page, _plex_own_episode())
        api.answers["forget"] = (409, {"error": "A job is working on this file. Try again when it finishes."})
        fx.open_file(authed_page, app_url, fx.EPISODE)
        _open_menu(authed_page)
        authed_page.locator("#inspResetForget").click()
        accept_app_confirm(authed_page)

        expect(authed_page.locator("#toastTitle")).to_have_text("Couldn't clear what this app found")
        expect(authed_page.locator("#toastBody")).to_have_text(
            "A job is working on this file. Try again when it finishes."
        )
        expect(authed_page.locator("#inspReset")).to_be_enabled()

    def test_another_file_opened_during_a_reset_has_its_buttons(self, authed_page: Page, app_url: str) -> None:
        api = fx.install(authed_page)
        api.hold_writes = {"forget"}
        fx.open_file(authed_page, app_url, fx.EPISODE)
        _open_menu(authed_page)
        authed_page.locator("#inspResetForget").click()
        accept_app_confirm(authed_page)
        expect(authed_page.locator("#inspRedetect")).to_be_disabled()

        authed_page.locator("#inspShowResults").click()
        authed_page.locator("#inspQuery").fill(fx.FILM)
        authed_page.locator("#inspQuery").press("Enter")

        expect(authed_page.locator("#inspPath")).to_have_text(fx.FILM)
        expect(authed_page.locator("#inspRedetect")).to_be_enabled()
        expect(authed_page.locator("#inspReset")).to_be_enabled()
        with authed_page.expect_response(lambda r: r.url.endswith(FORGET)):
            api.release_writes()
        expect(authed_page.locator("#inspRedetect")).to_be_enabled()

    def test_the_menu_is_disabled_while_a_request_is_in_flight(self, authed_page: Page, app_url: str) -> None:
        api = fx.install(authed_page, _plex_own_episode())
        api.hold_writes.add("forget")
        fx.open_file(authed_page, app_url, fx.EPISODE)
        _open_menu(authed_page)
        authed_page.locator("#inspResetForget").click()
        accept_app_confirm(authed_page)

        expect(authed_page.locator("#inspReset")).to_be_disabled()
        api.release_writes()
        expect(authed_page.locator("#inspReset")).to_be_enabled()
