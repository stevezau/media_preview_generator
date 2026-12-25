"""E2E: Servers → Edit → "Intro & Credits" tab, the Plex database-write confirmation, and the Libraries tab's
Intro & Credits column (where ``markers.library_ids`` is chosen).

Every API the tab touches is mocked with ``page.route``: the server list and the single-server GET, the PUT the
Save button sends (captured), ``GET /api/markers/servers/<id>/status`` (the capability matrix) and the shared
Jellyfin/Emby ``POST /api/servers/<id>/install-plugin``. Save tests assert the ``markers`` block the page sends, not
just that a PUT happened.
"""

from __future__ import annotations

import copy
import json
import re
from datetime import datetime

import pytest
from playwright.sync_api import Page, Route, expect

from ._helpers import (
    CONFIRMED_AT,
    MORE,
    PLEX_DB,
    _mock_server_page,
    _open_tab,
    _plex_markers_on,
    _plex_ready_details,
    _plex_server,
    _save_and_read_put,
    _status,
    _switch_tab,
    _tooltip,
    _vendor_server,
    expect_modal_shown,
    settle,
    touch_edit_form,
    wait_until,
    watch_modal_shown,
)
from ._mocks import _fulfill_json, mock_servers_refresh_libraries

PLEX_DB_DIR = "/plex/Library/Application Support/Plex Media Server/Plug-in Support/Databases"
SAME_HOST_HINT = (
    "Map Plex's config folder into both containers from the identical host path "
    "(on unRAID, don't mix /mnt/user and /mnt/cache)."
)


def _lib_toggle(page: Page, lib_id: str):
    """A library's Intro & Credits switch on the Libraries tab."""
    return page.locator(f"#editLibraryList .markers-lib-toggle[data-id='{lib_id}']")


def _previews_toggle(page: Page, lib_id: str):
    return page.locator(f"#editLibraryList .edit-lib-toggle[data-id='{lib_id}']")


def _markers_column_header(page: Page):
    return page.locator("#editLibraryTable th.markers-lib-col")


def _wait_for_status(page: Page) -> None:
    # The status answer re-renders an untouched Intro & Credits column; wait for it so a click can't race it.
    expect(page.locator("#markersStatusBlock")).to_contain_text("How markers get here", timeout=5000)


def _flip_switch_on(page: Page) -> None:
    # The switch is a Bootstrap form-switch; click its label so the change event fires like a user's click. A Plex
    # confirmation it opens ignores Cancel, OK and Escape until it has opened (``_plex_confirmation_open``).
    watch_modal_shown(page, "markersPlexConfirmModal")
    page.locator("label[for='markersEnabled']").click()


def _plex_confirmation_open(page: Page):
    modal = page.locator("#markersPlexConfirmModal")
    expect(modal).to_be_visible(timeout=5000)
    expect_modal_shown(page, "markersPlexConfirmModal")
    return modal


@pytest.mark.e2e
class TestPlexTab:
    def test_processing_groups_all_features_in_the_third_tab(self, authed_page: Page, app_url: str) -> None:
        server = _plex_server()
        status = _status(server, "ready", "Written into this Plex server's database", _plex_ready_details())
        _mock_server_page(authed_page, server, status)
        _open_tab(authed_page, app_url, server, tab="general")

        tabs = authed_page.locator("#editServerModal .nav-tabs .nav-link")
        expect(tabs.nth(6)).to_be_visible()  # Webhook & Scanner, un-hidden once the vendor is known
        assert tabs.evaluate_all("els => els.map((el) => el.dataset.bsTarget)") == [
            "#edit-tab-general",
            "#edit-tab-health",
            "#edit-tab-processing",
            "#edit-tab-libraries",
            "#edit-tab-paths",
            "#edit-tab-excludes",
            "#edit-tab-automation",
        ]
        expect(tabs.nth(2)).to_have_text("Processing")

    def test_ready_status_renders(self, authed_page: Page, app_url: str) -> None:
        server = _plex_server()
        status = _status(server, "ready", "Written into this Plex server's database", _plex_ready_details())
        _mock_server_page(authed_page, server, status)
        _open_tab(authed_page, app_url, server)

        block = authed_page.locator("#markersStatusBlock")
        expect(block).to_contain_text("How markers get here", timeout=5000)
        expect(block).to_contain_text("Written into this Plex server's database")
        expect(block).to_contain_text("Active")
        expect(block).to_contain_text(PLEX_DB_DIR)
        expect(block).to_contain_text("local disk")
        expect(block.locator(".markers-detection")).to_have_text("On")
        expect(block).to_contain_text("it can replace this app's markers, which are then written again")
        expect(block.locator(".alert-warning")).to_have_count(0)

        expect(authed_page.locator("#markersPlexRedetectGroup")).to_be_visible()
        expect(authed_page.locator("#markersRedetectRestore")).to_be_checked()
        expect(authed_page.locator("#markersEmbyRedetectGroup")).to_be_hidden()
        expect(authed_page.locator("#markersEnabled")).not_to_be_checked()

    def test_ready_status_through_a_node_names_the_plex_database_node(self, authed_page: Page, app_url: str) -> None:
        server = _plex_server()
        details = {**_plex_ready_details(), "agent": {"state": "connected", "url": "http://plexbox:9494"}}
        status = _status(server, "ready", "Written into this Plex server's database", details)
        _mock_server_page(authed_page, server, status)
        _open_tab(authed_page, app_url, server)

        block = authed_page.locator("#markersStatusBlock")
        expect(block).to_contain_text("through the Plex database node", timeout=5000)
        titles = " ".join(
            block.locator("[title], [data-bs-original-title]").evaluate_all(
                "els => els.map(e => e.getAttribute('title') || e.getAttribute('data-bs-original-title'))"
            )
        )
        assert "agent" not in (block.inner_text() + titles).lower()

    def test_tab_points_to_the_libraries_tab_instead_of_listing_libraries(
        self, authed_page: Page, app_url: str
    ) -> None:
        server = _plex_server(_plex_markers_on())
        _mock_server_page(authed_page, server, _status(server, "ready", "", _plex_ready_details()))
        _open_tab(authed_page, app_url, server)

        tab = authed_page.locator("#edit-tab-markers")
        expect(tab.locator("input[type='checkbox'][data-id]")).to_have_count(0)
        pointer = authed_page.locator("#markersLibrariesPointer")
        expect(pointer).to_have_text("Once this is on, choose libraries on the Libraries tab.")

        pointer.get_by_role("link", name="Libraries").click()
        expect(authed_page.locator("#edit-tab-libraries")).to_be_visible(timeout=5000)
        expect(tab).to_be_hidden()
        expect(authed_page.locator('#editServerModal [data-bs-target="#edit-tab-libraries"]')).to_have_class(
            re.compile(r"\bactive\b")
        )
        expect(_lib_toggle(authed_page, "1")).to_be_visible()

    def test_photo_library_is_not_selectable(self, authed_page: Page, app_url: str) -> None:
        server = _plex_server(_plex_markers_on(["1", "phone"]))
        server["libraries"].append(
            {"id": "phone", "name": "Phone", "kind": "photo", "enabled": True, "remote_paths": []}
        )
        _mock_server_page(authed_page, server, _status(server, "ready", "", _plex_ready_details()))
        _open_tab(authed_page, app_url, server)
        _wait_for_status(authed_page)
        _switch_tab(authed_page, "libraries")
        cell = authed_page.locator("#editLibraryList tr[data-lib-id='phone'] .markers-lib-cell")
        expect(cell).to_contain_text("Not supported")
        expect(cell.locator("span")).to_have_attribute("title", "Intro & Credits supports movie and TV libraries only")
        expect(cell.locator("input")).to_have_count(0)
        body = _save_and_read_put(authed_page, "plex-1")
        assert body["markers"]["library_ids"] == ["1"]

    def test_detection_on_with_keep_plex_says_plexs_markers_are_kept(self, authed_page: Page, app_url: str) -> None:
        server = _plex_server(
            {
                "enabled": True,
                "library_ids": None,
                "plex": {"db_write_confirmed_at": "2026-09-01T10:00:00+00:00", "on_plex_redetect": "keep_plex"},
            }
        )
        _mock_server_page(authed_page, server, _status(server, "ready", "", _plex_ready_details()))
        _open_tab(authed_page, app_url, server)
        block = authed_page.locator("#markersStatusBlock")
        expect(block).to_contain_text("it can replace this app's markers; Plex's are kept", timeout=5000)
        expect(block).not_to_contain_text("which are then written again")

    @pytest.mark.parametrize(
        ("detection", "badge"),
        [({"intro": "scheduled", "credits": "scheduled"}, "On"), ({"intro": "never", "credits": "never"}, "Off")],
        ids=["detection-on", "detection-off"],
    )
    def test_detection_and_database_rows_explain_themselves(
        self, authed_page: Page, app_url: str, detection, badge
    ) -> None:
        server = _plex_server()
        details = _plex_ready_details(detection=detection)
        _mock_server_page(authed_page, server, _status(server, "ready", "", details))
        _open_tab(authed_page, app_url, server)
        block = authed_page.locator("#markersStatusBlock")
        expect(block.locator(".markers-detection")).to_have_text(badge, timeout=5000)

        def icon_of(label: str):
            value = block.locator(".markers-kv-label", has_text=label).locator("xpath=following-sibling::div[1]")
            icon = value.locator(".info-icon")
            expect(icon).to_have_count(1)
            return icon

        def tip_of(label: str) -> str:
            icon = icon_of(label)
            return _tooltip(icon)

        def detail_of(label: str) -> str:
            return icon_of(label).get_attribute("data-explain-html")

        # Short hover; the rest is the ⓘ's detail, which a click opens.
        assert tip_of("Plex's own detection") == "Whether Plex finds intros and credits itself. Click for more."
        assert "Generate intro / credits video markers" in detail_of("Plex's own detection")
        assert '"When Plex has its own markers" below decides what happens then.' in detail_of("Plex's own detection")
        assert tip_of("Database location") == (
            "The folder of Plex's library database, as this app sees it. Click for more."
        )
        assert "A network share can't be written safely." in detail_of("Database location")
        expect(icon_of("Database location")).to_have_class(re.compile(r"\binfo-icon-more\b"))

    def test_ready_plex_whose_plex_pass_couldnt_be_checked_shows_the_warning(
        self, authed_page: Page, app_url: str
    ) -> None:
        server = _plex_server()
        details = _plex_ready_details(plex_pass=None, plex_version=None, detection={"intro": None, "credits": None})
        status = _status(server, "ready", "", details)
        warning = "Can't reach Plex to confirm Plex Pass, so markers wait until Plex answers"
        status["capability"]["warning"] = warning
        _mock_server_page(authed_page, server, status)
        _open_tab(authed_page, app_url, server)

        block = authed_page.locator("#markersStatusBlock")
        expect(block.locator(".alert-warning")).to_have_count(1, timeout=5000)
        expect(block.locator(".alert-warning")).to_contain_text(warning)
        expect(block).not_to_contain_text("Active")
        expect(block).to_contain_text("local disk")

    def test_plex_markers_setting_is_named_and_explained_before_and_after_we_publish(
        self, authed_page: Page, app_url: str
    ) -> None:
        server = _plex_server()
        _mock_server_page(authed_page, server, _status(server, "ready", "", _plex_ready_details()))
        _open_tab(authed_page, app_url, server)
        group = authed_page.locator("#markersPlexRedetectGroup")
        expect(group.locator(".fw-semibold")).to_have_text("When Plex has its own markers")
        expect(group.locator("[role='group']")).to_have_attribute("aria-label", "When Plex has its own markers")
        expect(group.locator("label[for='markersRedetectRestore']")).to_have_text("Use this app's markers")
        expect(group.locator("label[for='markersRedetectKeep']")).to_have_text("Keep Plex's")
        expect(group.locator("#markersRedetectRestore")).to_have_attribute("value", "restore")
        expect(group.locator("#markersRedetectKeep")).to_have_attribute("value", "keep_plex")
        icon = group.locator(".info-icon")
        tooltip = _tooltip(icon)
        assert tooltip == "Which markers win when Plex has intro or credits markers of its own. Click for more."
        icon.click()
        expect(authed_page.locator("#globalInfoTitle")).to_have_text("When Plex has its own markers", timeout=5000)
        expect(authed_page.locator("#globalInfoBody")).to_contain_text(
            "Plex's stay until you switch to Use this app's markers or Plex removes them."
        )

    def test_flip_then_cancel_unticks_switch_and_sends_nothing(self, authed_page: Page, app_url: str) -> None:
        server = _plex_server()
        captured = _mock_server_page(
            authed_page,
            server,
            _status(server, "ready", "Written into this Plex server's database", _plex_ready_details()),
        )
        _open_tab(authed_page, app_url, server)
        expect(authed_page.locator("#markersStatusBlock")).to_contain_text("Active", timeout=5000)

        _flip_switch_on(authed_page)
        modal = _plex_confirmation_open(authed_page)
        expect(modal).to_contain_text(
            "Plex has no way for apps to add intro or credits markers, so this app writes them into Plex's "
            "database, where Plex stores its own."
        )
        expect(modal).to_contain_text("Tested on Plex 1.43.")
        expect(modal).to_contain_text("Checked: local disk")
        expect(modal).to_contain_text(SAME_HOST_HINT)
        authed_page.locator("#markersPlexConfirmCancel").click()
        expect(modal).to_be_hidden(timeout=5000)
        expect(authed_page.locator("#markersEnabled")).not_to_be_checked()
        settle(authed_page)  # let any stray request reach the route
        assert captured["puts"] == []

    def test_escape_closes_only_the_confirmation(self, authed_page: Page, app_url: str) -> None:
        server = _plex_server()
        captured = _mock_server_page(
            authed_page,
            server,
            _status(server, "ready", "Written into this Plex server's database", _plex_ready_details()),
        )
        _open_tab(authed_page, app_url, server)
        _flip_switch_on(authed_page)
        modal = _plex_confirmation_open(authed_page)
        # Keyboard focus lands in the confirmation, not in the Edit dialog behind it.
        expect(modal).to_contain_text("Enable for Plex")
        authed_page.wait_for_function(
            "document.activeElement && document.activeElement.closest('#markersPlexConfirmModal')"
        )

        authed_page.keyboard.press("Escape")
        expect(modal).to_be_hidden(timeout=5000)
        expect(authed_page.locator("#editServerModal")).to_be_visible()
        expect(authed_page.locator("#markersEnabled")).not_to_be_checked()
        assert captured["puts"] == []

    def test_flip_enable_save_sends_confirmation(self, authed_page: Page, app_url: str) -> None:
        server = _plex_server()
        _mock_server_page(
            authed_page,
            server,
            _status(server, "ready", "Written into this Plex server's database", _plex_ready_details()),
        )
        _open_tab(authed_page, app_url, server)
        expect(authed_page.locator("#markersStatusBlock")).to_contain_text("Active", timeout=5000)

        _flip_switch_on(authed_page)
        _plex_confirmation_open(authed_page)
        authed_page.locator("#markersPlexConfirmOk").click()
        expect(authed_page.locator("#markersPlexConfirmModal")).to_be_hidden(timeout=5000)
        expect(authed_page.locator("#markersEnabled")).to_be_checked()

        body = _save_and_read_put(authed_page, "plex-1")
        markers = body["markers"]
        confirmed = markers["plex"]["db_write_confirmed_at"]
        assert isinstance(confirmed, str) and datetime.fromisoformat(confirmed)
        assert markers == {
            "enabled": True,
            "library_ids": None,
            "plex": {"db_write_confirmed_at": confirmed, "on_plex_redetect": "restore"},
        }

    def test_save_with_switch_on_and_no_confirmation_asks_and_cancel_blocks_put(
        self, authed_page: Page, app_url: str
    ) -> None:
        server = _plex_server()
        captured = _mock_server_page(
            authed_page,
            server,
            _status(server, "ready", "Written into this Plex server's database", _plex_ready_details()),
        )
        _open_tab(authed_page, app_url, server)
        # Ticked without a change event (e.g. the modal was dismissed some other way): Save must still ask.
        authed_page.evaluate("document.getElementById('markersEnabled').checked = true")
        touch_edit_form(authed_page)
        watch_modal_shown(authed_page, "markersPlexConfirmModal")
        authed_page.locator("#editServerSave").click()
        _plex_confirmation_open(authed_page)
        authed_page.locator("#markersPlexConfirmCancel").click()
        expect(authed_page.locator("#markersPlexConfirmModal")).to_be_hidden(timeout=5000)
        settle(authed_page)  # let any stray request reach the route
        assert captured["puts"] == []
        expect(authed_page.locator("#editServerModal")).to_be_visible()
        expect(authed_page.locator("#editServerSave")).to_be_enabled()

    def test_untick_library_and_keep_plex_are_sent(self, authed_page: Page, app_url: str) -> None:
        server = _plex_server(_plex_markers_on())
        _mock_server_page(
            authed_page,
            server,
            _status(server, "ready", "Written into this Plex server's database", _plex_ready_details()),
        )
        _open_tab(authed_page, app_url, server, tab="libraries")
        _wait_for_status(authed_page)
        expect(_lib_toggle(authed_page, "2")).to_be_checked()

        _lib_toggle(authed_page, "2").click()
        expect(_lib_toggle(authed_page, "2")).not_to_be_checked()
        _switch_tab(authed_page, "markers")
        authed_page.locator("label[for='markersRedetectKeep']").click()

        body = _save_and_read_put(authed_page, "plex-1")
        assert body["markers"] == {
            "enabled": True,
            "library_ids": ["1"],
            "plex": {"db_write_confirmed_at": CONFIRMED_AT, "on_plex_redetect": "keep_plex"},
        }

    def test_already_confirmed_server_skips_modal(self, authed_page: Page, app_url: str) -> None:
        stored_at = "2026-09-01T10:00:00+00:00"
        server = _plex_server(
            {
                "enabled": False,
                "library_ids": None,
                "plex": {"db_write_confirmed_at": stored_at, "on_plex_redetect": "restore"},
            }
        )
        _mock_server_page(
            authed_page,
            server,
            _status(server, "ready", "Written into this Plex server's database", _plex_ready_details()),
        )
        _open_tab(authed_page, app_url, server)
        expect(authed_page.locator("#markersStatusBlock")).to_contain_text("Active", timeout=5000)

        _flip_switch_on(authed_page)
        expect(authed_page.locator("#markersEnabled")).to_be_checked()
        expect(authed_page.locator("#markersPlexConfirmModal")).to_be_hidden()

        body = _save_and_read_put(authed_page, "plex-1")
        assert body["markers"] == {
            "enabled": True,
            "library_ids": None,
            "plex": {"db_write_confirmed_at": stored_at, "on_plex_redetect": "restore"},
        }

    def test_network_share_warns_and_modal_says_network_share(self, authed_page: Page, app_url: str) -> None:
        server = _plex_server()
        message = (
            "Plex's database is on a network share (nfs4). The app must run on the same machine as Plex to write "
            "markers; Plex stays read-only."
        )
        details = {
            "db_path": PLEX_DB,
            "fs_type": "nfs4",
            "network_filesystem": True,
            "plex_pass": True,
            "plex_version": "1.43.0.10162",
        }
        _mock_server_page(authed_page, server, _status(server, "needs_local_db", message, details))
        _open_tab(authed_page, app_url, server)

        block = authed_page.locator("#markersStatusBlock")
        expect(block.locator(".alert-warning")).to_contain_text(message, timeout=5000)
        expect(block).to_contain_text("network share (nfs4)")

        _flip_switch_on(authed_page)
        modal = authed_page.locator("#markersPlexConfirmModal")
        expect(modal).to_be_visible(timeout=5000)
        expect(modal).to_contain_text("Checked: network share. Marker writes stay off.")
        expect(modal).to_contain_text(SAME_HOST_HINT)

    def test_confirm_modal_same_machine_text_without_an_agent(self, authed_page: Page, app_url: str) -> None:
        server = _plex_server()
        _mock_server_page(
            authed_page,
            server,
            _status(server, "ready", "Written into this Plex server's database", _plex_ready_details()),
        )
        _open_tab(authed_page, app_url, server)

        _flip_switch_on(authed_page)
        modal = authed_page.locator("#markersPlexConfirmModal")
        expect(modal).to_be_visible(timeout=5000)
        expect(modal).to_contain_text("This app must run on the same machine as Plex.")
        expect(modal).to_contain_text(SAME_HOST_HINT)
        expect(authed_page.locator("#markersPlexConfirmSameMachineHint")).to_be_visible()
        expect(modal).not_to_contain_text("The Plex database node writes the markers")

    def test_confirm_modal_drops_the_same_machine_advice_when_the_agent_is_on(
        self, authed_page: Page, app_url: str
    ) -> None:
        server = _plex_server()
        _mock_server_page(
            authed_page,
            server,
            _status(server, "ready", "Written into this Plex server's database", _plex_ready_details()),
        )
        nodes = {"nodes": [{"id": "node-pc", "name": "gaming-pc", "roles": ["plex_db"], "legacy": False}]}
        authed_page.route("**/api/nodes", lambda route: _fulfill_json(route, nodes))
        _open_tab(authed_page, app_url, server)

        # Picked live in the form, unsaved — the dialog reads the Plex database choice the user just made.
        _switch_tab(authed_page, "general")
        select = authed_page.locator("#markersPlexDatabase")
        expect(select.locator("option[value='node-pc']")).to_be_attached(timeout=5000)
        select.select_option("node-pc")
        _switch_tab(authed_page, "processing")
        _flip_switch_on(authed_page)
        modal = authed_page.locator("#markersPlexConfirmModal")
        expect(modal).to_be_visible(timeout=5000)
        expect(modal).to_contain_text(
            "The Plex database node writes the markers on the Plex machine, so this app can run anywhere."
        )
        expect(modal).not_to_contain_text("This app must run on the same machine as Plex.")
        # The last check looked at the saved route, not the one just picked.
        expect(authed_page.locator("#markersPlexConfirmLocal")).to_have_text("The disk is checked after you save.")
        # The config-folder sub-line's text() is still in the DOM (untouched innerHTML), but the element itself
        # is display:none — textContent-based assertions above see the text; visibility is what actually matters.
        expect(authed_page.locator("#markersPlexConfirmSameMachineHint")).to_be_hidden()

    def test_different_path_to_the_database_shows_the_advice_once_and_a_local_disk(
        self, authed_page: Page, app_url: str
    ) -> None:
        server = _plex_server()
        message = (
            f"Plex is running, but not with the database file this app sees at {PLEX_DB}. Mount the exact folder "
            "Plex uses, on the same machine (on unRAID, the same /mnt/cache or /mnt/user path Plex uses)."
        )
        details = {
            "db_path": PLEX_DB,
            "fs_type": "fuse.shfs",
            "network_filesystem": False,
            "lock_holder": False,
            "plex_pass": True,
            "plex_version": "1.43.0.10162",
        }
        _mock_server_page(authed_page, server, _status(server, "needs_local_db", message, details))
        _open_tab(authed_page, app_url, server)

        alert = authed_page.locator("#markersStatusBlock .alert-warning")
        expect(alert).to_contain_text(message, timeout=5000)
        text = alert.inner_text()
        assert text.lower().count("unraid") == 1, f"same-host-path advice not shown exactly once: {text!r}"
        # The disk itself is local; the problem is the path, which the warning explains.
        expect(authed_page.locator("#markersStatusBlock")).to_contain_text("local disk")

    def test_an_unrecognised_disk_is_not_called_a_network_share(self, authed_page: Page, app_url: str) -> None:
        server = _plex_server()
        message = (
            "Plex's database is on a filesystem this app doesn't recognise as a local disk (fuse.foo); "
            "Plex stays read-only."
        )
        details = {
            "db_path": PLEX_DB,
            "fs_type": "fuse.foo",
            "network_filesystem": False,
            "plex_pass": True,
            "plex_version": "1.43.0.10162",
        }
        _mock_server_page(authed_page, server, _status(server, "needs_local_db", message, details))
        _open_tab(authed_page, app_url, server)

        block = authed_page.locator("#markersStatusBlock")
        expect(block).to_contain_text("unrecognised disk (fuse.foo)", timeout=5000)
        expect(block).not_to_contain_text("network share")

        _flip_switch_on(authed_page)
        modal = authed_page.locator("#markersPlexConfirmModal")
        expect(modal).to_be_visible(timeout=5000)
        expect(modal).to_contain_text("Checked: unrecognised disk (fuse.foo). Marker writes stay off.")

    @pytest.mark.parametrize(
        ("state", "message", "details", "expected"),
        [
            (
                "needs_pass",
                "This Plex server has no Plex Pass, so Plex won't show any markers.",
                {
                    "db_path": PLEX_DB,
                    "fs_type": "ext4",
                    "lock_holder": True,
                    "plex_pass": False,
                    "plex_version": "1.43",
                },
                ["Not active"],
            ),
            (
                "needs_plex_detection_once",
                "Plex hasn't created its marker tag yet. Run Plex's own intro or credits detection once on any item, "
                "then try again.",
                _plex_ready_details(detection={"intro": "never", "credits": "never"}),
                ["Active", "local disk"],
            ),
            (
                "unsupported_schema",
                "Plex's database has more than one marker tag row, so it's unclear which one Plex serves; not writing "
                "markers.",
                _plex_ready_details(),
                ["Active"],
            ),
            (
                "unreachable",
                "Plex doesn't have its database open through this folder right now (Plex is stopped, or this app sees "
                "a different path to the file). Plex's database is only written while Plex is running.",
                {"db_path": PLEX_DB, "fs_type": "ext4", "lock_holder": False},
                ["local disk"],
            ),
            ("unknown", "Couldn't check this server (TimeoutError)", {}, ["Written into this Plex server's database"]),
            (
                "misconfigured",
                f"Plex database not found at {PLEX_DB}",
                {"plex_pass": True, "plex_version": "1.43"},
                ["Active"],
            ),
            ("disabled", "This server is turned off on the Servers page", {}, ["How markers get here"]),
        ],
    )
    def test_not_ready_states_show_the_message(
        self, authed_page: Page, app_url: str, state: str, message: str, details: dict, expected: list[str]
    ) -> None:
        server = _plex_server()
        _mock_server_page(authed_page, server, _status(server, state, message, details))
        _open_tab(authed_page, app_url, server)
        block = authed_page.locator("#markersStatusBlock")
        expect(block.locator(".alert-warning")).to_contain_text(message, timeout=5000)
        for text in expected:
            expect(block).to_contain_text(text)

    def test_status_error_offers_retry(self, authed_page: Page, app_url: str) -> None:
        server = _plex_server()
        captured = _mock_server_page(
            authed_page,
            server,
            _status(server, "ready", "Written into this Plex server's database", _plex_ready_details()),
            status_code=500,
        )
        _open_tab(authed_page, app_url, server)
        block = authed_page.locator("#markersStatusBlock")
        expect(block).to_contain_text("Couldn't check this server right now", timeout=5000)
        calls_before = captured["status_calls"]

        captured["state"]["status_code"] = 200
        block.locator("a", has_text="Retry").click()
        expect(block).to_contain_text("Active", timeout=5000)
        assert captured["status_calls"] == calls_before + 1

    def test_status_error_says_so_on_the_plex_database_line_too(self, authed_page: Page, app_url: str) -> None:
        server = _plex_server()
        server["markers"]["plex"]["agent"] = {"enabled": True, "node_id": "n-pc"}
        _mock_server_page(authed_page, server, _status(server, "ready", "", _plex_ready_details()))
        node = {"id": "n-pc", "name": "gaming-pc", "state": "ready", "roles": ["plex_db"]}
        authed_page.route("**/api/nodes", lambda route: _fulfill_json(route, {"nodes": [node]}))
        held = TestOverlappingStatusChecks._hold_status(authed_page, server)
        _open_tab(authed_page, app_url, server, tab="general")
        line = authed_page.locator("#markersAgentState")
        # The node list redraws the line too, so it has to be in before the status check fails.
        expect(authed_page.locator("#markersPlexDatabase option[value='n-pc']")).to_contain_text("gaming-pc")
        wait_until(authed_page, lambda: held)
        expect(line).to_contain_text("Checking")

        _fulfill_json(held[0], {"error": "No"}, status=500)

        expect(line).to_contain_text("Couldn't check this server right now")
        expect(line.locator(".spinner-border")).to_have_count(0)
        expect(line.locator("#markersAgentCheckBtn")).to_be_visible()

    def test_save_without_opening_tab_keeps_stored_markers(self, authed_page: Page, app_url: str) -> None:
        stored = {
            "enabled": True,
            # An explicit list that equals the default selection must not be collapsed to null by a save that
            # never touched the tab.
            "library_ids": ["1", "2"],
            "plex": {"db_write_confirmed_at": "2026-09-01T10:00:00+00:00", "on_plex_redetect": "keep_plex"},
        }
        server = _plex_server(copy.deepcopy(stored))
        _mock_server_page(
            authed_page,
            server,
            _status(server, "ready", "Written into this Plex server's database", _plex_ready_details()),
        )
        authed_page.goto(f"{app_url}/servers")
        edit_btn = authed_page.locator(".edit-server-btn[data-id='plex-1']")
        edit_btn.wait_for(state="visible", timeout=10000)
        edit_btn.click()
        expect(authed_page.locator("#editServerModal")).to_be_visible(timeout=5000)

        body = _save_and_read_put(authed_page, "plex-1")
        assert body["markers"] == stored

    def test_a_save_answered_while_the_dialog_opens_still_closes_it(self, authed_page: Page, app_url: str) -> None:
        # Bootstrap ignores hide() while a dialog is still opening, so a save answered then left the dialog open over
        # a finished save. A 2 s opening makes that window certain; force=True clicks without waiting it out.
        server = _plex_server()
        captured = _mock_server_page(
            authed_page,
            server,
            _status(server, "ready", "Written into this Plex server's database", _plex_ready_details()),
        )
        authed_page.goto(f"{app_url}/servers")
        authed_page.add_style_tag(content="#editServerModal .modal-dialog { transition-duration: 2s !important; }")
        edit_btn = authed_page.locator(".edit-server-btn[data-id='plex-1']")
        edit_btn.wait_for(state="visible", timeout=10000)
        edit_btn.click()
        expect(authed_page.locator("#editServerModal")).to_be_visible(timeout=5000)
        assert authed_page.evaluate(
            "() => bootstrap.Modal.getInstance(document.getElementById('editServerModal'))._isTransitioning"
        ), "the click must land while the dialog is still opening"

        touch_edit_form(authed_page)
        authed_page.locator("#editServerSave").click(force=True)
        expect(authed_page.locator("#editServerModal")).to_be_hidden(timeout=6000)
        assert len(captured["puts"]) == 1

    def test_a_dialog_hidden_in_the_same_tick_it_was_shown_ends_up_hidden(
        self, authed_page: Page, app_url: str
    ) -> None:
        server = _plex_server()
        _mock_server_page(authed_page, server, None)
        authed_page.goto(f"{app_url}/servers")
        authed_page.locator(".edit-server-btn[data-id='plex-1']").wait_for(state="visible", timeout=10000)

        authed_page.evaluate(
            "() => { const el = document.getElementById('editServerModal');"
            " bootstrap.Modal.getOrCreateInstance(el).show(); hideModalSafely(el); }"
        )

        expect(authed_page.locator("#editServerModal")).to_be_hidden(timeout=5000)

    def test_a_save_answered_after_the_dialog_was_closed_and_reopened_leaves_it_open(
        self, authed_page: Page, app_url: str
    ) -> None:
        # The user saved, closed the dialog before the answer and opened it again: the late answer is for the dialog
        # they closed, so it mustn't close the one they're now working in.
        server = _plex_server()
        _mock_server_page(
            authed_page,
            server,
            _status(server, "ready", "Written into this Plex server's database", _plex_ready_details()),
        )
        held: list[Route] = []

        def hold_puts(route: Route) -> None:
            if route.request.method == "PUT":
                held.append(route)
            else:
                route.fallback()

        authed_page.route(f"**/api/servers/{server['id']}", hold_puts)
        authed_page.goto(f"{app_url}/servers")
        edit_btn = authed_page.locator(".edit-server-btn[data-id='plex-1']")
        edit_btn.wait_for(state="visible", timeout=10000)
        watch_modal_shown(authed_page, "editServerModal")  # its Cancel is ignored while it opens
        edit_btn.click()
        modal = authed_page.locator("#editServerModal")
        expect(modal).to_be_visible(timeout=5000)
        touch_edit_form(authed_page)
        authed_page.locator("#editServerSave").click()
        authed_page.wait_for_function("() => document.querySelector('#editServerSave').disabled")
        assert len(held) == 1

        expect_modal_shown(authed_page, "editServerModal")
        modal.locator(".modal-footer [data-bs-dismiss='modal']").click()
        expect(modal).to_be_hidden(timeout=5000)
        edit_btn.click()
        expect(modal).to_be_visible(timeout=5000)
        authed_page.wait_for_function(
            "() => !bootstrap.Modal.getInstance(document.getElementById('editServerModal'))._isTransitioning"
        )
        # The reopened dialog is clean, so its Save starts disabled; an edit enables it once the old save's answer
        # (still held) releases the in-flight state.
        touch_edit_form(authed_page)
        held[0].fulfill(status=200, content_type="application/json", body=json.dumps(server))
        authed_page.wait_for_function("() => !document.querySelector('#editServerSave').disabled")
        settle(authed_page)  # let any stray request reach the route

        expect(modal).to_be_visible()


@pytest.mark.e2e
class TestOverlappingStatusChecks:
    @staticmethod
    def _hold_status(page: Page, server: dict) -> list[Route]:
        """Every status request from now on waits to be answered, "Check again"'s ``?refresh=1`` too."""
        held: list[Route] = []
        page.route(re.compile(rf"/api/markers/servers/{server['id']}/status"), lambda route: held.append(route))
        return held

    def test_an_older_answer_that_arrives_last_changes_nothing(self, authed_page: Page, app_url: str) -> None:
        page = authed_page
        server = _plex_server()
        _mock_server_page(page, server, _status(server, "ready", "", _plex_ready_details()))
        held = self._hold_status(page, server)
        _open_tab(page, app_url, server)
        wait_until(page, lambda: len(held) == 1)
        page.locator("#editServerCancel").click()
        expect(page.locator("#editServerModal")).to_be_hidden()
        watch_modal_shown(page, "editServerModal")
        page.locator(f".edit-server-btn[data-id='{server['id']}']").click()
        expect_modal_shown(page, "editServerModal")
        _switch_tab(page, "markers")
        wait_until(page, lambda: len(held) == 2)

        _fulfill_json(held[1], _status(server, "ready", "", _plex_ready_details()))
        block = page.locator("#markersStatusBlock")
        expect(block).not_to_contain_text("Checking")
        shown = block.inner_text()
        with page.expect_response(lambda r: r.status == 500):
            _fulfill_json(held[0], {"error": "No"}, status=500)
        settle(page)

        expect(block).to_have_text(shown, use_inner_text=True)

    def test_check_again_is_gone_while_its_check_runs(self, authed_page: Page, app_url: str) -> None:
        page = authed_page
        server = _plex_server()
        server["markers"]["plex"]["agent"] = {"enabled": True, "node_id": "n-pc"}
        details = {**_plex_ready_details(), "agent": {"state": "unreachable"}}
        _mock_server_page(page, server, _status(server, "ready", "", details))
        node = {"id": "n-pc", "name": "gaming-pc", "state": "ready", "roles": ["plex_db"]}
        page.route("**/api/nodes", lambda route: _fulfill_json(route, {"nodes": [node]}))
        # The database choice and its check are on the Connection tab.
        _open_tab(page, app_url, server, tab="general")
        button = page.locator("#markersAgentCheckBtn")
        expect(button).to_be_visible()
        held = self._hold_status(page, server)

        button.click()

        wait_until(page, lambda: len(held) == 1)
        expect(button).to_have_count(0)
        expect(page.locator("#markersAgentState")).to_contain_text("Checking")
        _fulfill_json(held[0], _status(server, "ready", "", details))
        expect(button).to_be_visible()


@pytest.mark.e2e
class TestJellyfinTab:
    def test_needs_plugin_install_button_posts_to_existing_route(self, authed_page: Page, app_url: str) -> None:
        server = _vendor_server("jellyfin", "jf-1")
        captured = _mock_server_page(
            authed_page, server, _status(server, "needs_plugin", "Install the Media Preview Bridge plugin")
        )
        _open_tab(authed_page, app_url, server)
        block = authed_page.locator("#markersStatusBlock")
        expect(block).to_contain_text("Media Preview Bridge plugin", timeout=5000)
        expect(block).to_contain_text("Not installed")
        btn = authed_page.locator("#markersInstallPluginBtn")
        expect(btn).to_have_text("Install")

        btn.click()
        expect(block).to_contain_text("Jellyfin is restarting", timeout=5000)
        assert captured["installs"] == [
            {"method": "POST", "url": f"{app_url}/api/servers/jf-1/install-plugin"},
        ]
        expect(authed_page.locator("#markersPlexRedetectGroup")).to_be_hidden()
        expect(authed_page.locator("#markersEmbyRedetectGroup")).to_be_hidden()

    def test_plugin_outdated_offers_update(self, authed_page: Page, app_url: str) -> None:
        server = _vendor_server("jellyfin", "jf-1")
        status = _status(
            server,
            "plugin_outdated",
            "Update Media Preview Bridge (installed 1.2.0.0) to get markers support",
            {"plugin_version": "1.2.0.0"},
        )
        _mock_server_page(authed_page, server, status)
        _open_tab(authed_page, app_url, server)
        block = authed_page.locator("#markersStatusBlock")
        expect(block).to_contain_text("Update needed", timeout=5000)
        expect(block.locator(".markers-plugin-installed")).to_have_text("(installed 1.2.0.0)")
        expect(authed_page.locator("#markersInstallPluginBtn")).to_have_text("Update")

    @pytest.mark.parametrize(("vendor", "server_id"), [("jellyfin", "jf-1"), ("emby", "emby-1")])
    def test_plugin_outdated_without_a_version_says_it_isnt_known(
        self, authed_page: Page, app_url: str, vendor, server_id
    ) -> None:
        server = _vendor_server(vendor, server_id)
        status = _status(
            server,
            "plugin_outdated",
            "Update Media Preview Bridge (installed unknown) to get markers support",
            {"plugin_version": None},
        )
        _mock_server_page(authed_page, server, status)
        _open_tab(authed_page, app_url, server)
        block = authed_page.locator("#markersStatusBlock")
        expect(block.locator(".markers-plugin-installed")).to_have_text("(installed version unknown)", timeout=5000)
        plugin_row = block.locator(".markers-kv-label", has_text="Plugin").locator("xpath=following-sibling::div[1]")
        tip = plugin_row.locator(".info-icon")
        assert _tooltip(tip) == (
            "This version of the plugin can't take intro and credits markers. Update installs the newest version."
        )

    def test_ready_shows_version_and_what_it_can_show(self, authed_page: Page, app_url: str) -> None:
        server = _vendor_server("jellyfin", "jf-1")
        status = _status(
            server,
            "ready",
            "Media Preview Bridge plugin",
            {"plugin_version": "1.5.0.0", "can_show": ["intro", "credits", "recap", "preview"]},
        )
        _mock_server_page(authed_page, server, status)
        _open_tab(authed_page, app_url, server)
        block = authed_page.locator("#markersStatusBlock")
        expect(block).to_contain_text("1.5.0.0", timeout=5000)
        expect(block).to_contain_text("Intro · credits · recap · preview")
        expect(authed_page.locator("#markersInstallPluginBtn")).to_have_count(0)
        expect(block.locator(".alert-warning")).to_have_count(0)

    @pytest.mark.parametrize(
        ("state", "message"),
        [
            ("misconfigured", "Jellyfin rejected this server's credentials; reconnect it"),
            (
                "misconfigured",
                "Jellyfin refused the Media Preview Bridge markers endpoint; this server's API key or user needs "
                "administrator rights",
            ),
            ("unreachable", "Can't reach this Jellyfin server"),
            ("unknown", "Couldn't check this server (ConnectionError)"),
        ],
    )
    def test_not_ready_states_show_the_message(self, authed_page: Page, app_url: str, state: str, message: str) -> None:
        server = _vendor_server("jellyfin", "jf-1")
        _mock_server_page(authed_page, server, _status(server, state, message))
        _open_tab(authed_page, app_url, server)
        block = authed_page.locator("#markersStatusBlock")
        expect(block.locator(".alert-warning")).to_contain_text(message, timeout=5000)
        expect(block).to_contain_text("Intro · credits · recap · preview")
        expect(authed_page.locator("#markersInstallPluginBtn")).to_have_count(0)

    def test_jellyfin_save_sends_libraries_without_plex_block(self, authed_page: Page, app_url: str) -> None:
        server = _vendor_server("jellyfin", "jf-1")
        _mock_server_page(
            authed_page, server, _status(server, "ready", "Media Preview Bridge plugin", {"plugin_version": "1.5.0.0"})
        )
        _open_tab(authed_page, app_url, server)
        _wait_for_status(authed_page)
        _flip_switch_on(authed_page)
        _switch_tab(authed_page, "libraries")
        expect(_lib_toggle(authed_page, "3")).not_to_be_checked()
        _lib_toggle(authed_page, "3").click()
        body = _save_and_read_put(authed_page, "jf-1")
        assert body["markers"] == {"enabled": True, "library_ids": ["1", "2", "3"]}


@pytest.mark.e2e
class TestEmbyTab:
    def test_needs_plugin_listed_in_the_catalog_installs_and_rechecks(self, authed_page: Page, app_url: str) -> None:
        server = _vendor_server("emby", "emby-1")
        captured = _mock_server_page(
            authed_page, server,
            _status(server, "needs_plugin", "Install the Media Preview Bridge for Emby plugin", {"catalog_listed": True}),
        )  # fmt: skip
        _open_tab(authed_page, app_url, server)
        block = authed_page.locator("#markersStatusBlock")
        expect(block).to_contain_text("Media Preview Bridge for Emby plugin", timeout=5000)
        expect(block).to_contain_text("Not installed")
        can_show = block.locator("div.markers-kv-label:text-is('Can show') + div")
        expect(can_show).to_have_text("Intro · credits start")
        expect(can_show).not_to_contain_text("left out")
        tooltip = _tooltip(can_show.locator(".info-icon"))
        assert tooltip == (
            "Emby before 4.11.0.14 has no credits end: Skip Credits skips to the end of the file, past any scene after "
            f"the credits. {MORE}"
        )
        assert "the newest plugin sends the credits end" in can_show.locator(".info-icon").get_attribute(
            "data-explain-html"
        )
        authed_page.locator("#markersInstallPluginBtn").click()
        expect(block).to_contain_text("Emby is restarting", timeout=5000)
        assert captured["installs"] == [{"method": "POST", "url": f"{app_url}/api/servers/emby-1/install-plugin"}]

    @pytest.mark.parametrize("vendor", ["emby", "jellyfin"])
    @pytest.mark.parametrize("reopened", [False, True], ids=["dialog-left-open", "dialog-reopened"])
    def test_the_status_is_polled_after_a_plugin_install_until_the_plugin_answers(
        self, authed_page: Page, app_url: str, vendor: str, reopened: bool
    ) -> None:
        server = _vendor_server(vendor, f"{vendor}-1")
        needs_plugin = _status(server, "needs_plugin", "Install the plugin", {"catalog_listed": True})
        _mock_server_page(authed_page, server, needs_plugin)
        answer = {"status": needs_plugin}
        asked: list[str] = []

        def status(route: Route) -> None:
            asked.append(route.request.url)
            _fulfill_json(route, answer["status"])

        # The wait asks with ?refresh=1, so this has to take the request with and without it.
        authed_page.route(re.compile(rf"/api/markers/servers/{server['id']}/status"), status)
        authed_page.clock.install()
        _open_tab(authed_page, app_url, server)
        block = authed_page.locator("#markersStatusBlock")
        authed_page.locator("#markersInstallPluginBtn").click()
        expect(block).to_contain_text("is restarting. Checking until it answers", timeout=5000)
        if reopened:
            # The new dialog reads the status itself; the old one's wait must not read it too.
            authed_page.locator("#editServerModal .btn-close").first.click()
            expect(authed_page.locator("#editServerModal")).to_be_hidden()
            authed_page.locator(f".edit-server-btn[data-id='{server['id']}']").click()
            expect(authed_page.locator("#editServerModal")).to_be_visible()
            wait_until(authed_page, lambda: len(asked) == 2)
        calls_before = len(asked)

        # Still the old plugin: asked again, and again later.
        authed_page.clock.run_for(3_500)
        if not reopened:
            wait_until(authed_page, lambda: len(asked) == calls_before + 1)
        answer["status"] = _status(server, "ready", "", {"plugin_version": "9.9.0.0"})
        authed_page.clock.run_for(3_500)

        if reopened:
            settle(authed_page)
            assert len(asked) == calls_before
            return
        expect(block).to_contain_text("9.9.0.0")
        expect(authed_page.locator("#markersInstallPluginBtn")).to_have_count(0)
        # The poll that found it, and the fresh read that draws it. Then the wait is over.
        wait_until(authed_page, lambda: len(asked) == calls_before + 3)
        authed_page.clock.run_for(10_000)
        settle(authed_page)
        assert len(asked) == calls_before + 3

    def test_setup_health_links_the_manual_install_guide_when_the_catalog_has_no_plugin(
        self, authed_page: Page, app_url: str
    ) -> None:
        server = _vendor_server("emby", "emby-1")
        captured = _mock_server_page(
            authed_page, server, _status(server, "needs_plugin", "Install the plugin", {"catalog_listed": True})
        )
        action = {"action": "install_plugin", "args": {}, "confirm": None}
        check = {"id": "plugin_installed", "label": "Plugin", "ok": False, "severity": "critical",
                 "current": "not installed", "recommended": "installed", "fix_action": "enable",
                 "actions": {"enable": action}}  # fmt: skip
        readiness = {
            "vendor": "emby",
            "overall_ok": False,
            "sections": [{"id": "plugin", "title": "Plugin", "ok": False, "severity": "critical", "checks": [check]}],
        }
        authed_page.route("**/api/servers/*/previews-readiness", lambda route: _fulfill_json(route, readiness))
        captured["install_answer"] = {"ok": False, "manual": True, "error": "Not in the Emby catalog"}
        _open_tab(authed_page, app_url, server, tab="health")

        authed_page.locator('#editReadinessBody button[data-direction="enable"]').click()

        link = authed_page.locator("#editReadinessBody a.rd-manual-install")
        expect(link).to_have_text("Install by hand", timeout=5000)
        expect(link).to_have_attribute("href", re.compile(r"#emby-the-media-preview-bridge-for-emby-plugin$"))

    def test_needs_plugin_not_in_the_catalog_links_the_manual_install_guide(
        self, authed_page: Page, app_url: str
    ) -> None:
        server = _vendor_server("emby", "emby-1")
        _mock_server_page(
            authed_page, server,
            _status(server, "needs_plugin", "Install the Media Preview Bridge for Emby plugin", {"catalog_listed": False}),
        )  # fmt: skip
        _open_tab(authed_page, app_url, server)
        link = authed_page.locator("#markersStatusBlock a.markers-manual-install")
        expect(link).to_have_text("Install by hand", timeout=5000)
        expect(link).to_have_attribute(
            "href", re.compile(r"mediapreviewgenerator\.dev/guides/#emby-the-media-preview-bridge-for-emby-plugin$")
        )
        expect(authed_page.locator("#markersInstallPluginBtn")).to_have_count(0)

    def test_catalog_unreadable_also_links_the_manual_install_guide(self, authed_page: Page, app_url: str) -> None:
        # catalog_listed is null when Emby's own catalog couldn't be read (not False: the plugin just isn't
        # confirmed listed) — same "no Install button, link the guide" treatment as a confirmed False.
        server = _vendor_server("emby", "emby-1")
        _mock_server_page(
            authed_page, server,
            _status(server, "needs_plugin", "Install the Media Preview Bridge for Emby plugin", {"catalog_listed": None}),
        )  # fmt: skip
        _open_tab(authed_page, app_url, server)
        link = authed_page.locator("#markersStatusBlock a.markers-manual-install")
        expect(link).to_have_text("Install by hand", timeout=5000)
        expect(authed_page.locator("#markersInstallPluginBtn")).to_have_count(0)

    def test_install_that_needs_a_manual_install_shows_the_answer(self, authed_page: Page, app_url: str) -> None:
        server = _vendor_server("emby", "emby-1")
        captured = _mock_server_page(
            authed_page, server,
            _status(server, "needs_plugin", "Install the Media Preview Bridge for Emby plugin", {"catalog_listed": True}),
        )  # fmt: skip
        error = "Media Preview Bridge for Emby isn't in the Emby plugin catalog yet; install it by hand (see the Intro & Credits guide)"
        captured["install_answer"] = {
            "ok": False,
            "manual": True,
            "error": error,
            "steps": [{"step": "catalog", "ok": False, "detail": error}],
        }
        _open_tab(authed_page, app_url, server)
        authed_page.locator("#markersInstallPluginBtn").click()
        result = authed_page.locator("#markersInstallResult")
        expect(result).to_contain_text(error, timeout=5000)
        link = result.locator("a.markers-manual-install")
        expect(link).to_have_text("Install by hand")
        expect(link).to_have_attribute(
            "href", re.compile(r"mediapreviewgenerator\.dev/guides/#emby-the-media-preview-bridge-for-emby-plugin$")
        )

    def test_install_that_fails_partway_shows_the_error_without_a_manual_link(
        self, authed_page: Page, app_url: str
    ) -> None:
        # manual: false (the catalog listed the plugin fine; a later step — queueing the install or the restart —
        # failed instead) must never get the "Install by hand" link: there's nothing to install by hand here.
        server = _vendor_server("emby", "emby-1")
        captured = _mock_server_page(
            authed_page, server,
            _status(server, "needs_plugin", "Install the Media Preview Bridge for Emby plugin", {"catalog_listed": True}),
        )  # fmt: skip
        error = "queue_install failed: ConnectionError"
        captured["install_answer"] = {
            "ok": False,
            "manual": False,
            "error": error,
            "steps": [
                {"step": "catalog", "ok": True, "detail": "listed"},
                {"step": "queue_install", "ok": False, "detail": error},
            ],
        }
        _open_tab(authed_page, app_url, server)
        authed_page.locator("#markersInstallPluginBtn").click()
        result = authed_page.locator("#markersInstallResult")
        expect(result).to_have_text(error, timeout=5000)
        expect(result.locator("a.markers-manual-install")).to_have_count(0)

    def test_outdated_offers_update(self, authed_page: Page, app_url: str) -> None:
        server = _vendor_server("emby", "emby-1")
        status = _status(
            server,
            "plugin_outdated",
            "Update Media Preview Bridge for Emby (installed 0.9.0.0) to get markers support",
            {"plugin_version": "0.9.0.0"},
        )
        _mock_server_page(authed_page, server, status)
        _open_tab(authed_page, app_url, server)
        expect(authed_page.locator("#markersStatusBlock")).to_contain_text("Update needed", timeout=5000)
        expect(authed_page.locator("#markersStatusBlock .markers-plugin-installed")).to_have_text("(installed 0.9.0.0)")
        expect(authed_page.locator("#markersInstallPluginBtn")).to_have_text("Update")

    @pytest.mark.parametrize(
        ("credits_end", "can_show_text", "has_info"),
        [(True, "Intro · credits", False), (False, "Intro · credits start", True)],
        ids=["credits-end", "start-only"],
    )
    def test_can_show_follows_the_plugins_credits_end(
        self, authed_page: Page, app_url: str, credits_end: bool, can_show_text: str, has_info: bool
    ) -> None:
        server = _vendor_server("emby", "emby-1")
        details = {"plugin_version": "1.1.0.0", "credits_end": credits_end}
        _mock_server_page(
            authed_page, server, _status(server, "ready", "Media Preview Bridge for Emby plugin", details)
        )
        _open_tab(authed_page, app_url, server)
        can_show = authed_page.locator("#markersStatusBlock div.markers-kv-label:text-is('Can show') + div")
        expect(can_show).to_have_text(can_show_text, timeout=5000)
        expect(can_show.locator(".info-icon")).to_have_count(1 if has_info else 0)

    def test_ready_shows_the_version_without_a_warning(self, authed_page: Page, app_url: str) -> None:
        server = _vendor_server("emby", "emby-1")
        _mock_server_page(
            authed_page,
            server,
            _status(server, "ready", "Media Preview Bridge for Emby plugin", {"plugin_version": "1.0.0.0"}),
        )
        _open_tab(authed_page, app_url, server)
        block = authed_page.locator("#markersStatusBlock")
        expect(block).to_contain_text("1.0.0.0", timeout=5000)
        expect(block.locator(".alert-warning")).to_have_count(0)
        expect(authed_page.locator("#markersInstallPluginBtn")).to_have_count(0)

    @pytest.mark.parametrize(
        ("state", "message", "details"),
        [
            ("ready", "Media Preview Bridge for Emby plugin", {"plugin_version": "1.0.0.0"}),
            ("needs_plugin", "Install the Media Preview Bridge for Emby plugin", {"catalog_listed": True}),
        ],
        ids=["ready", "needs-plugin"],
    )
    def test_no_premiere_key_says_viewers_cant_skip_intros(
        self, authed_page: Page, app_url: str, state: str, message: str, details: dict
    ) -> None:
        server = _vendor_server("emby", "emby-1")
        status = _status(server, state, message, {**details, "intro_skip_registered": False})
        _mock_server_page(authed_page, server, status)
        _open_tab(authed_page, app_url, server)
        premiere = authed_page.locator("#markersStatusBlock div.markers-kv-label:text-is('Emby Premiere') + div")
        note = premiere.locator(".badge.bg-warning-subtle.markers-premiere-note")
        expect(note).to_have_text(
            "Viewers can't skip intros: this Emby server has no Emby Premiere key. Skip Credits (Up Next) still works.",
            timeout=5000,
        )
        tooltip = _tooltip(premiere.locator(".info-icon"))
        assert tooltip == "Emby only lets viewers skip intros on servers with Emby Premiere."

    @pytest.mark.parametrize("registered", [True, None], ids=["premiere-key", "couldnt-be-read"])
    def test_a_premiere_key_or_an_unread_registration_shows_no_note(
        self, authed_page: Page, app_url: str, registered: bool | None
    ) -> None:
        server = _vendor_server("emby", "emby-1")
        details = {"plugin_version": "1.0.0.0"}
        if registered is not None:
            details["intro_skip_registered"] = registered
        _mock_server_page(
            authed_page, server, _status(server, "ready", "Media Preview Bridge for Emby plugin", details)
        )
        _open_tab(authed_page, app_url, server)
        block = authed_page.locator("#markersStatusBlock")
        expect(block).to_contain_text("1.0.0.0", timeout=5000)
        expect(block.locator(".markers-premiere-note")).to_have_count(0)
        expect(block).not_to_contain_text("Emby Premiere")

    def test_emby_save_sends_switch_and_libraries(self, authed_page: Page, app_url: str) -> None:
        server = _vendor_server("emby", "emby-1")
        _mock_server_page(
            authed_page,
            server,
            _status(server, "ready", "Media Preview Bridge for Emby plugin", {"plugin_version": "1.0.0.0"}),
        )
        _open_tab(authed_page, app_url, server)
        _wait_for_status(authed_page)
        _flip_switch_on(authed_page)
        expect(authed_page.locator("#markersPlexConfirmModal")).to_be_hidden()
        _switch_tab(authed_page, "libraries")
        expect(_lib_toggle(authed_page, "3")).not_to_be_checked()  # Sports is off by default
        _lib_toggle(authed_page, "3").click()
        body = _save_and_read_put(authed_page, "emby-1")
        assert body["markers"] == {
            "enabled": True,
            "library_ids": ["1", "2", "3"],
            "emby": {"on_emby_redetect": "restore"},
        }

    def test_emby_markers_setting_is_named_and_explained(self, authed_page: Page, app_url: str) -> None:
        server = _vendor_server("emby", "emby-1")
        status = _status(server, "ready", "Media Preview Bridge for Emby plugin", {"plugin_version": "1.0.0.0"})
        _mock_server_page(authed_page, server, status)
        _open_tab(authed_page, app_url, server)
        group = authed_page.locator("#markersEmbyRedetectGroup")
        expect(group).to_be_visible(timeout=5000)
        expect(authed_page.locator("#markersPlexRedetectGroup")).to_be_hidden()
        expect(group.locator(".fw-semibold")).to_have_text("When Emby has its own markers")
        expect(group.locator("[role='group']")).to_have_attribute("aria-label", "When Emby has its own markers")
        expect(group.locator("label[for='markersEmbyRedetectRestore']")).to_have_text("Use this app's markers")
        expect(group.locator("label[for='markersEmbyRedetectKeep']")).to_have_text("Keep Emby's")
        expect(group.locator("#markersEmbyRedetectRestore")).to_have_attribute("value", "restore")
        expect(group.locator("#markersEmbyRedetectKeep")).to_have_attribute("value", "keep_emby")
        expect(group.locator("#markersEmbyRedetectRestore")).to_be_checked()
        icon = group.locator(".info-icon")
        tooltip = _tooltip(icon)
        assert tooltip == "Which markers win when Emby has intro or credits markers of its own. Click for more."
        detail = authed_page.locator("#infoEmbyOwnMarkersTpl").evaluate("tpl => tpl.content.textContent")
        assert "from its intro detection (Emby Premiere) or another plugin" in detail
        assert "Emby's stay until you switch to Use this app's markers or Emby removes them." in detail

    @pytest.mark.parametrize(
        ("stored", "click", "sent"), [("restore", "Keep", "keep_emby"), ("keep_emby", "Restore", "restore")]
    )
    def test_emby_markers_setting_loads_the_stored_choice_and_sends_the_new_one(
        self, authed_page: Page, app_url: str, stored: str, click: str, sent: str
    ) -> None:
        markers = {"enabled": True, "library_ids": ["1"], "emby": {"on_emby_redetect": stored}}
        server = _vendor_server("emby", "emby-1", markers)
        _mock_server_page(authed_page, server, _status(server, "ready", "", {"plugin_version": "1.0.0.0"}))
        _open_tab(authed_page, app_url, server)
        checked = "Keep" if stored == "keep_emby" else "Restore"
        expect(authed_page.locator(f"#markersEmbyRedetect{checked}")).to_be_checked(timeout=5000)
        authed_page.locator(f"label[for='markersEmbyRedetect{click}']").click()
        body = _save_and_read_put(authed_page, "emby-1")
        assert body["markers"] == {"enabled": True, "library_ids": ["1"], "emby": {"on_emby_redetect": sent}}

    def test_emby_unknown_state_shows_the_message(self, authed_page: Page, app_url: str) -> None:
        server = _vendor_server("emby", "emby-1")
        _mock_server_page(authed_page, server, _status(server, "unknown", "Couldn't check this server (ValueError)"))
        _open_tab(authed_page, app_url, server)
        block = authed_page.locator("#markersStatusBlock")
        expect(block.locator(".alert-warning")).to_contain_text("Couldn't check this server (ValueError)", timeout=5000)
        expect(block).not_to_contain_text("Not installed")


@pytest.mark.e2e
class TestLibrariesTabIntroCreditsColumn:
    """Servers → Edit → Libraries: the Previews switch per library and, while Intro & Credits is on, its own column.

    The two columns write different keys of one PUT: Previews → ``libraries[].enabled``, Intro & Credits →
    ``markers.library_ids``. Save tests assert both, so a switch that leaked into the other key would fail.
    """

    def test_column_is_hidden_while_intro_and_credits_is_off(self, authed_page: Page, app_url: str) -> None:
        server = _plex_server()
        _mock_server_page(authed_page, server, _status(server, "ready", "", _plex_ready_details()))
        _open_tab(authed_page, app_url, server, tab="libraries")
        _wait_for_status(authed_page)

        expect(authed_page.locator("#editLibraryTable thead th")).to_have_text(
            ["Library", "Previews", "Intro & Credits", "Loudness", "Voice"]
        )
        expect(_previews_toggle(authed_page, "1")).to_be_visible()
        expect(_markers_column_header(authed_page)).to_be_hidden()
        for lib_id in ("1", "2", "3"):
            expect(_lib_toggle(authed_page, lib_id)).to_be_hidden()

    def test_column_shows_with_its_explanation_when_intro_and_credits_is_on(
        self, authed_page: Page, app_url: str
    ) -> None:
        server = _plex_server(_plex_markers_on())
        _mock_server_page(authed_page, server, _status(server, "ready", "", _plex_ready_details()))
        _open_tab(authed_page, app_url, server, tab="libraries")

        header = _markers_column_header(authed_page)
        expect(header).to_be_visible()
        expect(header).to_have_text("Intro & Credits")
        icon = header.locator(".info-icon")
        tooltip = _tooltip(icon)
        assert tooltip == (
            "Libraries that get intro and credits markers here, whatever their Previews switch says. Sports libraries "
            "start off."
        )
        for lib_id in ("1", "2", "3"):
            expect(_lib_toggle(authed_page, lib_id)).to_be_visible()
        expect(_lib_toggle(authed_page, "1")).to_have_attribute("aria-label", "Intro & Credits for Movies")
        expect(_previews_toggle(authed_page, "1")).to_have_attribute("aria-label", "Previews for Movies")

    def test_column_follows_the_switch_without_a_reload(self, authed_page: Page, app_url: str) -> None:
        server = _vendor_server("jellyfin", "jf-1")
        _mock_server_page(authed_page, server, _status(server, "ready", "", {"plugin_version": "1.5.0.0"}))
        _open_tab(authed_page, app_url, server, tab="libraries")
        expect(_markers_column_header(authed_page)).to_be_hidden()

        _switch_tab(authed_page, "markers")
        _flip_switch_on(authed_page)
        _switch_tab(authed_page, "libraries")
        expect(_markers_column_header(authed_page)).to_be_visible()
        expect(_lib_toggle(authed_page, "2")).to_be_visible()

        _switch_tab(authed_page, "markers")
        authed_page.locator("label[for='markersEnabled']").click()
        expect(authed_page.locator("#markersEnabled")).not_to_be_checked()
        _switch_tab(authed_page, "libraries")
        expect(_markers_column_header(authed_page)).to_be_hidden()
        expect(_lib_toggle(authed_page, "2")).to_be_hidden()

    def test_cancelled_plex_confirmation_leaves_the_column_hidden(self, authed_page: Page, app_url: str) -> None:
        server = _plex_server()
        _mock_server_page(authed_page, server, _status(server, "ready", "", _plex_ready_details()))
        _open_tab(authed_page, app_url, server)
        _flip_switch_on(authed_page)
        modal = _plex_confirmation_open(authed_page)
        authed_page.locator("#markersPlexConfirmCancel").click()
        expect(modal).to_be_hidden(timeout=5000)

        _switch_tab(authed_page, "libraries")
        expect(_markers_column_header(authed_page)).to_be_hidden()

    @pytest.mark.parametrize(
        ("library_ids", "checked"),
        [
            # null = the default set: every library but sports.
            (None, {"1": True, "2": True, "3": False}),
            # An explicit list is taken literally, a sports library included.
            (["3"], {"1": False, "2": False, "3": True}),
        ],
        ids=["null-default", "explicit-list"],
    )
    def test_column_shows_the_stored_choice(
        self, authed_page: Page, app_url: str, library_ids: list[str] | None, checked: dict[str, bool]
    ) -> None:
        server = _plex_server(_plex_markers_on(library_ids))
        _mock_server_page(authed_page, server, _status(server, "ready", "", _plex_ready_details()))
        _open_tab(authed_page, app_url, server, tab="libraries")
        _wait_for_status(authed_page)
        for lib_id, on in checked.items():
            if on:
                expect(_lib_toggle(authed_page, lib_id)).to_be_checked()
            else:
                expect(_lib_toggle(authed_page, lib_id)).not_to_be_checked()

    @pytest.mark.parametrize(
        ("stored", "flip", "sent"),
        [
            # The first change from the default set writes an explicit list.
            (None, "1", ["2"]),
            (None, "3", ["1", "2", "3"]),
            # A change that lands back on exactly the default set is sent as null, as the old tab did.
            (["1"], "2", None),
        ],
        ids=["untick-from-default", "tick-sports", "back-to-default"],
    )
    def test_flipping_a_library_sends_library_ids_and_leaves_previews_alone(
        self, authed_page: Page, app_url: str, stored: list[str] | None, flip: str, sent: list[str] | None
    ) -> None:
        server = _plex_server(_plex_markers_on(stored))
        server["libraries"][1]["enabled"] = False  # TV Shows has previews off; the save must keep it off
        _mock_server_page(authed_page, server, _status(server, "ready", "", _plex_ready_details()))
        _open_tab(authed_page, app_url, server, tab="libraries")
        _wait_for_status(authed_page)

        _lib_toggle(authed_page, flip).click()
        body = _save_and_read_put(authed_page, "plex-1")

        assert body["markers"]["library_ids"] == sent
        assert body["markers"]["enabled"] is True
        assert [(lib["id"], lib["enabled"]) for lib in body["libraries"]] == [
            ("1", True),
            ("2", False),
            ("3", True),
        ]

    @pytest.mark.parametrize(
        "stored",
        # An explicit list equal to the default set must stay a list, not collapse to null.
        [None, ["1", "2"]],
        ids=["null-default", "explicit-list"],
    )
    def test_flipping_previews_leaves_library_ids_alone(
        self, authed_page: Page, app_url: str, stored: list[str] | None
    ) -> None:
        server = _plex_server(_plex_markers_on(stored))
        _mock_server_page(authed_page, server, _status(server, "ready", "", _plex_ready_details()))
        _open_tab(authed_page, app_url, server, tab="libraries")
        _wait_for_status(authed_page)

        _previews_toggle(authed_page, "1").click()
        expect(_previews_toggle(authed_page, "1")).not_to_be_checked()
        expect(_lib_toggle(authed_page, "1")).to_be_checked()
        body = _save_and_read_put(authed_page, "plex-1")

        assert [(lib["id"], lib["enabled"]) for lib in body["libraries"]] == [
            ("1", False),
            ("2", True),
            ("3", True),
        ]
        assert body["markers"]["library_ids"] == stored

    def test_a_flipped_library_survives_refresh_libraries(self, authed_page: Page, app_url: str) -> None:
        server = _plex_server(_plex_markers_on())
        _mock_server_page(authed_page, server, _status(server, "ready", "", _plex_ready_details()))
        refreshed = mock_servers_refresh_libraries(authed_page, count=4)
        _open_tab(authed_page, app_url, server, tab="libraries")
        _wait_for_status(authed_page)

        _lib_toggle(authed_page, "1").click()
        # The server now reports a fourth library: the single-server GET after the refresh returns it.
        server["libraries"].append({"id": "4", "name": "Kids", "kind": "movie", "enabled": True, "remote_paths": []})
        authed_page.locator("#editRefreshLibrariesBtn").click()
        expect(_lib_toggle(authed_page, "4")).to_be_visible(timeout=5000)
        assert refreshed == [f"{app_url}/api/servers/plex-1/refresh-libraries"]

        expect(_lib_toggle(authed_page, "1")).not_to_be_checked()
        expect(_lib_toggle(authed_page, "4")).to_be_checked()
        body = _save_and_read_put(authed_page, "plex-1")
        assert body["markers"]["library_ids"] == ["2", "4"]

    def test_fits_a_phone_screen(self, authed_page: Page, app_url: str) -> None:
        authed_page.set_viewport_size({"width": 390, "height": 844})
        server = _plex_server(_plex_markers_on())
        server["libraries"][0]["name"] = "Movies — Ultra HD Remux Collection"
        _mock_server_page(authed_page, server, _status(server, "ready", "", _plex_ready_details()))
        _open_tab(authed_page, app_url, server, tab="libraries")
        expect(_markers_column_header(authed_page)).to_be_visible()

        assert authed_page.evaluate("document.documentElement.scrollWidth") <= 390
        wrapper = authed_page.locator("#edit-tab-libraries .table-responsive")
        assert wrapper.evaluate("el => el.scrollWidth <= el.clientWidth"), "the table scrolls sideways at 390 px"
        box = authed_page.locator("#editLibraryTable").bounding_box()
        assert box is not None
        assert box["x"] >= 16 and box["x"] + box["width"] <= 390 - 16, box
        for lib_id in ("1", "2", "3"):
            expect(_lib_toggle(authed_page, lib_id)).to_be_in_viewport()
            expect(_previews_toggle(authed_page, lib_id)).to_be_in_viewport()


@pytest.mark.e2e
class TestSetupHealthMarkerRows:
    """Servers → Edit → Setup Health: where the Intro & Credits rows land, and what badge they carry.

    The payload is built by the real backend builder rather than hand-copied JSON, so a change to a row's
    severity or copy shows up here as a bucket or badge change instead of passing against a stale fixture.
    """

    def _open_health(self, page: Page, app_url: str, server: dict, payload: dict | list) -> dict:
        """Open Setup Health with ``payload`` served for the readiness probe.

        A list serves its first envelope until the page installs a plugin, then one envelope per probe with
        the last repeating — the shape a "click, then poll while the server restarts" flow needs. (The page
        probes readiness more than once before that: once per card on /servers, once on opening the modal.)
        """
        details = _plex_ready_details() if server["type"] == "plex" else {}
        captured = _mock_server_page(page, server, _status(server, "ready", "", details))
        envelopes = payload if isinstance(payload, list) else [payload]
        captured["probes_after_install"] = 0

        def readiness(route: Route) -> None:
            if not captured["installs"]:
                _fulfill_json(route, envelopes[0])
                return
            index = min(1 + captured["probes_after_install"], len(envelopes) - 1)
            captured["probes_after_install"] += 1
            _fulfill_json(route, envelopes[index])

        # Registered last, so it wins over the generic readiness stub inside _mock_server_page.
        page.route("**/api/servers/*/previews-readiness", readiness)
        _open_tab(page, app_url, server, tab="health")
        return captured

    def test_failing_rows_split_across_must_fix_and_recommended(self, authed_page: Page, app_url: str) -> None:
        from media_preview_generator.markers.readiness import MarkerFacts, plex_section

        # The libraries' own settings couldn't be read: the server-wide row, with its server-wide fix.
        facts = MarkerFacts(
            enabled=True,
            state="needs_pass",
            details={
                "plex_pass": False,
                "lock_holder": True,
                "fs_type": "ext4",
                "detection": {"intro": "scheduled", "credits": "never"},
            },
            libraries=(("2", "TV Shows"),),
            library_detection=None,
        )
        payload = {"vendor": "plex", "overall_ok": False, "sections": [plex_section(facts)]}

        self._open_health(authed_page, app_url, _plex_server(), payload)

        must_fix = authed_page.locator("#editReadinessBody details[data-tier='critical']")
        expect(must_fix).to_contain_text("Intro & Credits", timeout=5000)
        expect(must_fix).to_contain_text("Skip buttons need Plex Pass")
        expect(must_fix).to_contain_text("Nothing is written until the server has Plex Pass.")
        expect(must_fix).to_contain_text("not active")
        # Nothing this app can toggle → the shipped badge, and no "Manual" chip.
        expect(must_fix).to_contain_text("Change in Plex")
        expect(must_fix).not_to_contain_text("Manual")

        # The Recommended bucket stays folded while there is anything to fix — open it like a user would.
        recommended = authed_page.locator("#editReadinessBody details[data-tier='recommended']")
        recommended.locator("summary").click()
        expect(recommended).to_contain_text("Plex's own detection can replace your markers")
        expect(recommended.get_by_role("button", name="Set server-wide to Never")).to_be_visible()
        # Every recommended row carries the shipped Dismiss link.
        expect(recommended.get_by_text("Dismiss")).to_be_visible()

        expect(authed_page.locator("#editReadinessBadge")).to_have_text("Must fix")

    def test_agent_row_says_fix_on_the_agent_unlike_plex_pass(self, authed_page: Page, app_url: str) -> None:
        """One payload, two badges: the agent row's fix lives on the agent, Plex Pass's fix lives in Plex."""
        from media_preview_generator.markers.readiness import MarkerFacts, plex_section

        facts = MarkerFacts(
            enabled=True,
            state="agent_unavailable",
            details={"agent": {"state": "unreachable"}, "plex_pass": False},
        )
        payload = {"vendor": "plex", "overall_ok": False, "sections": [plex_section(facts)]}

        self._open_health(authed_page, app_url, _plex_server(), payload)

        must_fix = authed_page.locator("#editReadinessBody details[data-tier='critical']")
        expect(must_fix).to_contain_text("The Plex database node isn't answering", timeout=5000)
        expect(must_fix).to_contain_text("Skip buttons need Plex Pass")
        expect(must_fix).to_contain_text("Fix on the node")
        expect(must_fix).to_contain_text("Change in Plex")

    def test_database_row_with_an_agent_says_fix_on_the_agent(self, authed_page: Page, app_url: str) -> None:
        from media_preview_generator.markers.readiness import MarkerFacts, plex_section

        facts = MarkerFacts(
            enabled=True,
            state="needs_local_db",
            details={"agent": {"state": "connected"}, "fs_type": "nfs4", "db_path": "/agent/db"},
        )
        payload = {"vendor": "plex", "overall_ok": False, "sections": [plex_section(facts)]}

        self._open_health(authed_page, app_url, _plex_server(), payload)

        must_fix = authed_page.locator("#editReadinessBody details[data-tier='critical']")
        expect(must_fix).to_contain_text(
            "The Plex database node isn't on the machine with Plex's database", timeout=5000
        )
        expect(must_fix).to_contain_text("Fix on the node")
        expect(must_fix).not_to_contain_text("Change in Plex")

    @staticmethod
    def _detection_envelope(library_detection: dict | None, *, keep_plex: bool = False) -> dict:
        """Plex ready in every way but its own detection: on server-wide for both types, TV Shows and Movies."""
        from media_preview_generator.markers.readiness import MarkerFacts, plex_section

        facts = MarkerFacts(
            enabled=True,
            state="ready",
            details={
                "plex_pass": True,
                "lock_holder": True,
                "fs_type": "ext4",
                "detection": {"intro": "scheduled", "credits": "asap"},
            },
            keep_plex=keep_plex,
            libraries=(("2", "TV Shows"), ("1", "Movies")),
            library_detection=library_detection,
        )
        section = plex_section(facts)
        overall_ok = not any(c["ok"] is False and c["severity"] == "critical" for c in section["checks"])
        return {"vendor": "plex", "overall_ok": overall_ok, "sections": [section]}

    BOTH_ON = {
        "2": {"type": "show", "intro": True, "credits": True},
        "1": {"type": "movie", "intro": None, "credits": True},
    }
    TV_OFF = {**BOTH_ON, "2": {"type": "show", "intro": False, "credits": False}}
    HIDDEN_REASON = (
        'Plex\'s "Intro markers" and "Credits markers" are off for this library, and Plex then hides every skip '
        "marker in it, this app's included."
    )
    NEVER_NOTE = (
        "Don't want Plex detecting intros itself? Set Plex's server-wide \"Generate intro video markers\" and "
        '"Generate credits video markers" to Never instead. That stops Plex\'s detection and keeps skip buttons '
        "working."
    )

    def test_a_library_hiding_skip_markers_is_must_fix_with_turn_on(self, authed_page: Page, app_url: str) -> None:
        before, after = self._detection_envelope(self.TV_OFF), self._detection_envelope(self.BOTH_ON)
        self._open_health(authed_page, app_url, _plex_server(), before)
        turned_on: list = []

        # Registered after the page's own stub: once the Turn on POST has been answered, Plex reads TV Shows on.
        authed_page.route(
            "**/api/servers/*/previews-readiness", lambda route: _fulfill_json(route, after if turned_on else before)
        )

        def turn_on(route: Route) -> None:
            turned_on.append(route.request.post_data_json)
            _fulfill_json(route, {"ok": True, "library_id": "2", "prefs": turned_on[-1]["prefs"]})

        authed_page.route("**/api/servers/plex-1/plex-library-markers", turn_on)

        must_fix = authed_page.locator("#editReadinessBody details[data-tier='critical']")
        expect(must_fix).to_contain_text("TV Shows: skip buttons are hidden", timeout=5000)
        expect(must_fix).to_contain_text(self.HIDDEN_REASON)
        expect(must_fix.locator(".readiness-current")).to_contain_text("off")
        expect(must_fix.locator(".readiness-recommended")).to_contain_text("on")
        expect(must_fix).not_to_contain_text("Movies: skip buttons are hidden")
        expect(authed_page.locator("#editReadinessBody")).not_to_contain_text("Turn off")
        note = must_fix.locator(".readiness-note")
        expect(note).to_contain_text(self.NEVER_NOTE)
        expect(note.get_by_role("button", name="Set server-wide to Never")).to_be_visible()

        must_fix.get_by_role("button", name="Turn on").click()
        expect(authed_page.locator("#readinessConfirmBody")).to_contain_text("TV Shows only", timeout=5000)
        with authed_page.expect_response(
            lambda r: r.url.endswith("/api/servers/plex-1/plex-library-markers") and r.request.method == "POST"
        ) as answered:
            authed_page.locator("#readinessConfirmSubmit").click()

        assert answered.value.request.post_data_json == {
            "library_id": "2",
            "prefs": ["enableIntroMarkerGeneration", "enableCreditsMarkerGeneration"],
        }
        expect(authed_page.locator(".toast", has_text="Applied")).to_be_visible(timeout=10000)
        expect(authed_page.locator("#editReadinessBody details[data-tier='critical']")).to_have_count(0)
        assert len(turned_on) == 1

    def test_set_server_wide_to_never_sends_only_the_types_in_scope(self, authed_page: Page, app_url: str) -> None:
        movies_off = {**self.BOTH_ON, "1": {"type": "movie", "intro": None, "credits": False}}
        self._open_health(authed_page, app_url, _plex_server(), self._detection_envelope(movies_off))
        sent: list = []

        def never(route: Route) -> None:
            sent.append(route.request.post_data_json)
            _fulfill_json(route, {"ok": True, "types": sent[-1]["types"]})

        authed_page.route("**/api/servers/plex-1/plex-marker-detection", never)

        must_fix = authed_page.locator("#editReadinessBody details[data-tier='critical']")
        expect(must_fix).to_contain_text("Movies: skip buttons are hidden", timeout=5000)
        expect(must_fix).to_contain_text(
            'Plex\'s "Credits markers" is off for this library, and Plex then hides every credits marker in it, '
            "this app's included."
        )
        must_fix.locator(".readiness-note").get_by_role("button", name="Set server-wide to Never").click()
        expect(authed_page.locator("#readinessConfirmBody")).to_contain_text(
            "Generate credits video markers", timeout=5000
        )
        with authed_page.expect_response(
            lambda r: r.url.endswith("/api/servers/plex-1/plex-marker-detection") and r.request.method == "POST"
        ) as answered:
            authed_page.locator("#readinessConfirmSubmit").click()

        assert answered.value.request.post_data_json == {"types": ["credits"]}
        expect(authed_page.locator(".toast", has_text="Applied")).to_be_visible(timeout=10000)

    @pytest.mark.parametrize("button", ["#editReadinessFixCriticalBtn", "#editReadinessFixAllBtn"])
    def test_bulk_fixes_preview_turn_on_and_never_include_server_wide_never(
        self, authed_page: Page, app_url: str, button: str
    ) -> None:
        # Never reaches every library, so it is only ever set from its own button, with its own confirmation.
        self._open_health(authed_page, app_url, _plex_server(), self._detection_envelope(self.TV_OFF))
        expect(authed_page.locator("#editReadinessBody")).to_contain_text(
            "Plex's own detection can replace your markers", timeout=5000
        )

        authed_page.locator(button).click()

        plan = authed_page.locator("#readinessFixPlanList")
        expect(plan).to_contain_text("TV Shows: skip buttons are hidden", timeout=5000)
        expect(plan).to_contain_text(re.compile(r"off\s*→\s*on"))
        expect(plan).not_to_contain_text("Plex's own detection")
        expect(plan.locator("li")).to_have_count(1)

    def test_no_fix_all_when_server_wide_never_is_the_only_fix(self, authed_page: Page, app_url: str) -> None:
        self._open_health(authed_page, app_url, _plex_server(), self._detection_envelope(self.BOTH_ON))

        expect(authed_page.locator("#editReadinessBody")).to_contain_text(
            "Plex's own detection can replace your markers", timeout=5000
        )
        expect(authed_page.locator("#editReadinessFixControls")).to_be_hidden()

    def test_plexs_detection_row_offers_server_wide_never_not_turn_off(self, authed_page: Page, app_url: str) -> None:
        self._open_health(authed_page, app_url, _plex_server(), self._detection_envelope(self.BOTH_ON))

        recommended = authed_page.locator("#editReadinessBody details[data-tier='recommended']")
        expect(recommended).to_contain_text("Plex's own detection can replace your markers", timeout=5000)
        expect(recommended).to_contain_text(
            "Plex settings → Library → Generate intro and credits video markers → Never."
        )
        expect(recommended.locator(".readiness-recommended")).to_contain_text("Never")
        expect(recommended.get_by_role("button", name="Set server-wide to Never")).to_be_visible()
        expect(recommended.locator(".readiness-library")).to_have_count(0)
        expect(authed_page.locator("#editReadinessBody")).not_to_contain_text("Turn off")
        # Every library shows its markers: the passing row sits in All good.
        all_good = authed_page.locator("#editReadinessBody details[data-tier='ok']")
        expect(all_good).to_contain_text("Plex shows skip buttons in your Intro & Credits libraries")

    def test_keep_plex_shows_an_all_good_row_and_no_turn_off(self, authed_page: Page, app_url: str) -> None:
        self._open_health(authed_page, app_url, _plex_server(), self._detection_envelope(self.BOTH_ON, keep_plex=True))

        all_good = authed_page.locator("#editReadinessBody details[data-tier='ok']")
        expect(all_good).to_contain_text("Keeping Plex's own markers: its detection can stay on", timeout=5000)
        expect(authed_page.locator("#editReadinessBody details[data-tier='recommended']")).to_have_count(0)
        expect(authed_page.locator("#editReadinessBody")).not_to_contain_text("Turn off")
        expect(authed_page.locator("#editReadinessBody")).not_to_contain_text("Plex's own detection can replace")

    def test_the_feature_off_row_lands_in_all_good(self, authed_page: Page, app_url: str) -> None:
        """Emitted as recommended + ok, so it reads as a passing row rather than being dropped."""
        from media_preview_generator.markers.readiness import off_section

        payload = {"vendor": "plex", "overall_ok": True, "sections": [off_section()]}

        self._open_health(authed_page, app_url, _plex_server(), payload)

        all_good = authed_page.locator("#editReadinessBody details[data-tier='ok']")
        expect(all_good).to_contain_text("Intro & Credits", timeout=5000)
        expect(all_good).to_contain_text("Intro & Credits is off for this server")
        expect(all_good).to_contain_text("Nothing here is checked until you switch it on.")
        # No value pair on this row — the label already says the state.
        expect(all_good).not_to_contain_text("Currently")
        expect(authed_page.locator("#editReadinessBody details[data-tier='critical']")).to_have_count(0)
        expect(authed_page.locator("#editReadinessBadge")).to_have_text("Ready")

    def test_embys_markers_plugin_does_not_relabel_the_card(self, authed_page: Page, app_url: str) -> None:
        """Emby's markers rows share the ``plugin`` section id with Jellyfin's previews plugin.

        That id drives the header's sub-label, which says how PREVIEWS activate. Emby previews never touch a
        plugin, so a healthy Emby must still read "ready" — not Jellyfin's "ready (instant)".
        """
        from media_preview_generator.markers.readiness import MarkerFacts, emby_plugin_section

        facts = MarkerFacts(enabled=True, state="ready", details={"plugin_version": "1.4.0"})
        payload = {"vendor": "emby", "overall_ok": True, "sections": [emby_plugin_section(facts)]}

        self._open_health(authed_page, app_url, _vendor_server("emby", "emby-1"), payload)

        all_good = authed_page.locator("#editReadinessBody details[data-tier='ok']")
        expect(all_good).to_contain_text("Media Preview Bridge for Emby plugin", timeout=5000)
        expect(authed_page.locator("#editReadinessBadge")).to_have_text("Ready")

    def test_updating_an_outdated_plugin_waits_for_the_server_to_come_back(
        self, authed_page: Page, app_url: str
    ) -> None:
        """The update button must not report success while the server is still restarting.

        The plugin is already installed, so "is it installed" is true from the first poll; and while the
        server restarts it can't be read, so the "too old" row can't be built either — both halves of the
        convergence test have to hold before the toast.
        """
        from media_preview_generator.markers.readiness import MarkerFacts, emby_plugin_section

        outdated = MarkerFacts(enabled=True, state="plugin_outdated", details={"plugin_version": "1.2.0"})
        updated = MarkerFacts(enabled=True, state="ready", details={"plugin_version": "1.4.0"})
        envelopes = [
            {
                "vendor": "emby",
                "overall_ok": True,
                "sections": [emby_plugin_section(outdated, catalog_listed=True)],
            },
            # Mid-restart: Emby can't be read, so no plugin section is built at all.
            {"vendor": "emby", "overall_ok": True, "sections": []},
            {"vendor": "emby", "overall_ok": True, "sections": [emby_plugin_section(updated)]},
        ]

        captured = self._open_health(authed_page, app_url, _vendor_server("emby", "emby-1"), envelopes)
        recommended = authed_page.locator("#editReadinessBody details[data-tier='recommended']")
        expect(recommended).to_contain_text("The plugin is too old", timeout=5000)
        recommended.get_by_text("Apply recommended").click()

        # The confirmation modal, then the update itself.
        submit = authed_page.locator("#readinessConfirmSubmit")
        expect(submit).to_be_visible(timeout=5000)
        submit.click()
        expect(authed_page.locator(".toast", has_text="Applied")).to_be_visible(timeout=30000)

        assert captured["installs"], "the update must POST the install-plugin route"
        # The first probe after the POST saw a restarting server and must NOT have been accepted.
        assert captured["probes_after_install"] >= 2, (
            f"converged after {captured['probes_after_install']} probe(s) — the restarting one was accepted"
        )
        expect(authed_page.locator("#editReadinessBody")).not_to_contain_text("The plugin is too old")
