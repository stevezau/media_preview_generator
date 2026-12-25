"""Backend-real E2E: the Servers page's Edit dialog on a saved server, through the real PUT and back.

The server is seeded in settings.json with an address that doesn't answer, so there is something to edit.
"""

from __future__ import annotations

import json

import pytest
from playwright.sync_api import Locator, Page, expect

from ._helpers import _seeded_server, _switch_tab


@pytest.mark.e2e
@pytest.mark.parametrize(
    "shared_backend_app",
    [{"media_servers": [_seeded_server()]}],
    indirect=True,
)
class TestEditExistingServer:
    def test_edit_modal_prepopulates_from_saved_server(
        self,
        shared_backend_page,
        shared_backend_app: tuple[str, str],
    ) -> None:
        """Open Edit and verify name, URL and enabled state reflect saved state.

        This is the regression that protects "edit modal opened blank /
        with stale defaults / with another server's data" — three distinct
        bug classes that all look the same to the user.
        """
        app_url, _ = shared_backend_app

        shared_backend_page.goto(f"{app_url}/servers")
        shared_backend_page.wait_for_load_state("domcontentloaded")

        # Wait for the edit button — server cards render after /api/servers loads.
        edit_btn = shared_backend_page.locator(".edit-server-btn[data-id='plex-edit-test']")
        edit_btn.wait_for(state="visible", timeout=10000)
        edit_btn.click()

        # Modal opens — assert pre-populated values match the seeded server.
        expect(shared_backend_page.locator("#editServerModal")).to_be_visible(timeout=5000)
        expect(shared_backend_page.locator("#editServerDisplayName")).to_have_value("Original Plex", timeout=5000)
        expect(shared_backend_page.locator("#editServerUrl")).to_have_value("http://plex.invalid:32400")
        expect(shared_backend_page.locator("#editServerEnabled")).to_be_checked()

    def test_edit_save_persists_name_and_library_toggle_through_reload(
        self,
        shared_backend_page: Page,
        shared_backend_app: tuple[str, str],
    ) -> None:
        app_url, config_dir = shared_backend_app
        page = shared_backend_page
        seeded = {library["id"]: library["enabled"] for library in _seeded_server()["libraries"]}
        expected = {**seeded, "2": False}

        def open_dialog() -> None:
            page.locator(".edit-server-btn[data-id='plex-edit-test']").click()
            expect(page.locator("#editServerModal")).to_be_visible(timeout=5000)

        def toggle(library_id: str) -> Locator:
            return page.locator(f"#editLibraryList .edit-lib-toggle[data-id='{library_id}']")

        page.goto(f"{app_url}/servers")
        open_dialog()
        page.locator("#editServerDisplayName").fill("Renamed Plex")
        _switch_tab(page, "libraries")
        toggle("2").uncheck()
        page.locator("#editServerSave").click()
        expect(page.locator("#editServerModal")).to_be_hidden(timeout=10000)

        page.reload()
        open_dialog()
        expect(page.locator("#editServerDisplayName")).to_have_value("Renamed Plex")
        for library_id, enabled in expected.items():
            expect(toggle(library_id)).to_be_checked(checked=enabled)

        with open(f"{config_dir}/settings.json") as f:
            servers = json.load(f)["media_servers"]
        (saved,) = [s for s in servers if s["id"] == "plex-edit-test"]
        assert saved["name"] == "Renamed Plex"
        assert saved["type"] == "plex"
        assert {library["id"]: library["enabled"] for library in saved["libraries"]} == expected


def _seeded_server_with_mapping_row(row: dict) -> dict:
    """Same Plex entry with one path mapping row in the given server-prefix key shape."""
    server = _seeded_server()
    server["path_mappings"] = [{**row, "local_prefix": "/tmp", "webhook_prefixes": []}]
    return server


@pytest.mark.e2e
@pytest.mark.parametrize(
    "shared_backend_app",
    [
        pytest.param(
            {"media_servers": [_seeded_server_with_mapping_row({"remote_prefix": "/media/current"})]},
            id="remote_prefix_only",
        ),
        pytest.param(
            {"media_servers": [_seeded_server_with_mapping_row({"plex_prefix": "/media/current"})]},
            id="plex_prefix_only",
        ),
        pytest.param(
            {
                "media_servers": [
                    _seeded_server_with_mapping_row({"remote_prefix": "/media/current", "plex_prefix": "/media/stale"})
                ]
            },
            id="both_remote_wins",
        ),
    ],
    indirect=True,
)
class TestEditPathMappingPrefixKeys:
    def test_edit_form_shows_remote_prefix_and_saves_edit_to_both_keys(
        self,
        shared_backend_page,
        shared_backend_app: tuple[str, str],
    ) -> None:
        """The form shows the value the backend maps with (``remote_prefix``, else legacy ``plex_prefix``).

        Saving writes the edit to both keys. Showing ``plex_prefix`` and saving only
        ``plex_prefix`` left a stale ``remote_prefix`` in charge, so the edit had no effect.
        """
        app_url, config_dir = shared_backend_app

        shared_backend_page.goto(f"{app_url}/servers")
        shared_backend_page.wait_for_load_state("domcontentloaded")
        edit_btn = shared_backend_page.locator(".edit-server-btn[data-id='plex-edit-test']")
        edit_btn.wait_for(state="visible", timeout=10000)
        edit_btn.click()
        expect(shared_backend_page.locator("#editServerModal")).to_be_visible(timeout=5000)
        shared_backend_page.locator("button[data-bs-target='#edit-tab-paths']").click()

        remote_input = shared_backend_page.locator("#editPathMappingsTable tbody tr .pm-remote").first
        expect(remote_input).to_have_value("/media/current", timeout=5000)

        remote_input.fill("/media/edited")
        with shared_backend_page.expect_request(
            lambda req: req.method == "PUT" and req.url.endswith("/api/servers/plex-edit-test"), timeout=10000
        ) as put_info:
            shared_backend_page.locator("#editServerSave").click()
        expect(shared_backend_page.locator("#editServerModal")).to_be_hidden(timeout=10000)

        sent_rows = put_info.value.post_data_json["path_mappings"]
        assert sent_rows == [
            {
                "remote_prefix": "/media/edited",
                "plex_prefix": "/media/edited",
                "local_prefix": "/tmp",
                "webhook_prefixes": [],
            }
        ]
        with open(f"{config_dir}/settings.json") as f:
            on_disk = json.load(f)
        target = next(s for s in on_disk["media_servers"] if s.get("id") == "plex-edit-test")
        assert target["path_mappings"] == sent_rows
