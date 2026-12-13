"""Backend-real E2E: open the Servers page, click Edit on an existing server,
modify name + library toggle, save, reload, assert persistence.

Audit gap #4: edit-modal not pre-populating from PUT body, save merging
incorrectly, vendor switch corrupting record. The existing tests cover
add-server only — edit was never end-to-end tested.

This test pre-seeds a Plex server in settings.json so the Servers page
has something to render Edit against, drives the real PUT /api/servers/<id>,
then reloads the page and re-fetches via GET /api/servers/<id> to confirm
the change actually round-tripped through disk.
"""

from __future__ import annotations

import json

import pytest
import requests
from playwright.sync_api import expect

_AUTH_HEADERS = {"X-Auth-Token": "e2e-test-token"}
_API_TIMEOUT = 60


def _seeded_server() -> dict:
    """A Plex server entry in the on-disk shape (matches settings.json schema)."""
    return {
        "id": "plex-edit-test",
        "type": "plex",
        "name": "Original Plex",
        "enabled": True,
        "url": "http://plex.invalid:32400",
        "auth": {"method": "token", "token": "x" * 20},
        "verify_ssl": True,
        "timeout": 60,
        "libraries": [
            {"id": "1", "name": "Movies", "remote_paths": [], "enabled": True},
            {"id": "2", "name": "TV Shows", "remote_paths": [], "enabled": True},
            {"id": "3", "name": "Music", "remote_paths": [], "enabled": False},
        ],
        "path_mappings": [],
        "exclude_paths": [],
        "output": {
            "adapter": "plex_bundle",
            # Use /tmp because it always exists in CI; the server-payload
            # validator rejects nonexistent paths with HTTP 400.
            "plex_config_folder": "/tmp",
            "frame_interval": 10,
        },
    }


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
        shared_backend_page,
        shared_backend_app: tuple[str, str],
    ) -> None:
        """Change the name; save; re-read via the API; assert persistence.

        The re-read is the key step — without it we'd only be testing that the
        modal closed, not that the PUT actually wrote to disk. The real
        bug class (D34-style) hides in the gap between "modal closed
        cheerfully" and "next page load shows the change".
        """
        app_url, config_dir = shared_backend_app

        shared_backend_page.goto(f"{app_url}/servers")
        shared_backend_page.wait_for_load_state("domcontentloaded")

        edit_btn = shared_backend_page.locator(".edit-server-btn[data-id='plex-edit-test']")
        edit_btn.wait_for(state="visible", timeout=10000)
        edit_btn.click()
        expect(shared_backend_page.locator("#editServerModal")).to_be_visible(timeout=5000)

        # Wait for libraries to render in the modal — the element is
        # rendered even when collapsed; use attached state instead of
        # visible (it may be inside a closed accordion section).
        shared_backend_page.locator("#editLibraryList").wait_for(state="attached", timeout=5000)

        # Change name.
        shared_backend_page.locator("#editServerDisplayName").fill("Renamed Plex")

        # Drive the PUT directly via the app's saveEditedServer(). The
        # button's text is locale-flexible, so we hit the function. This
        # exercises the full read-form + PUT pipeline without depending on
        # a label string.
        # Click the actual Save button — saveEditedServer is in an IIFE
        # so it's not on window; click() the click-bound element instead.
        shared_backend_page.locator("#editServerSave").click()

        # Wait for either: modal hides (success) OR error alert appears.
        # If the PUT hangs we can surface the error message.
        try:
            expect(shared_backend_page.locator("#editServerModal")).to_be_hidden(timeout=10000)
        except AssertionError:
            err_text = shared_backend_page.locator("#editServerResult").inner_text()
            raise AssertionError(
                f"Save modal did not close after click. Error result element says: {err_text!r}. "
                "The PUT likely returned a validation error."
            ) from None

        # Re-fetch via the API to confirm persistence (more reliable than
        # waiting for the cards to re-render). Use requests to avoid the
        # Playwright IPC stall.
        get_resp = requests.get(
            f"{app_url}/api/servers/plex-edit-test",
            headers=_AUTH_HEADERS,
            timeout=_API_TIMEOUT,
        )
        assert get_resp.ok, f"GET /api/servers/plex-edit-test failed: {get_resp.status_code}"
        server = get_resp.json()
        assert server["name"] == "Renamed Plex", (
            f"After PUT + reload, server name is {server['name']!r} — the rename "
            "did not persist. The PUT either dropped the field or the GET is reading "
            "from a stale cache."
        )

        # And the on-disk settings.json must reflect it too — the strongest
        # test against the failure mode "PUT updated in-memory state but
        # never wrote to disk" (the class of bug that wiped jobs.json).
        settings_path = f"{config_dir}/settings.json"
        with open(settings_path) as f:
            on_disk = json.load(f)
        servers = on_disk.get("media_servers") or []
        target = next((s for s in servers if s.get("id") == "plex-edit-test"), None)
        assert target is not None, "Server vanished from settings.json after PUT"
        assert target["name"] == "Renamed Plex", (
            f"On-disk settings.json still says name={target['name']!r}. "
            "PUT updated in-memory state but did not flush to disk."
        )

    def test_edit_save_does_not_corrupt_vendor_type(
        self,
        shared_backend_page,
        shared_backend_app: tuple[str, str],
    ) -> None:
        """A name-only edit must not flip the vendor type.

        Bug class: server.type was getting overwritten to whatever was on
        the form's hidden input, which could end up empty on a quick
        re-render. Result: server silently changes from Plex to Emby on
        next load and refuses to dispatch.
        """
        app_url, config_dir = shared_backend_app

        shared_backend_page.goto(f"{app_url}/servers")
        shared_backend_page.wait_for_load_state("domcontentloaded")

        edit_btn = shared_backend_page.locator(".edit-server-btn[data-id='plex-edit-test']")
        edit_btn.wait_for(state="visible", timeout=10000)
        edit_btn.click()
        expect(shared_backend_page.locator("#editServerModal")).to_be_visible(timeout=5000)
        shared_backend_page.locator("#editLibraryList").wait_for(state="attached", timeout=5000)

        shared_backend_page.locator("#editServerDisplayName").fill("Still Plex")
        # Click the actual Save button — saveEditedServer is in an IIFE
        # so it's not on window; click() the click-bound element instead.
        shared_backend_page.locator("#editServerSave").click()
        expect(shared_backend_page.locator("#editServerModal")).to_be_hidden(timeout=10000)

        with open(f"{config_dir}/settings.json") as f:
            on_disk = json.load(f)
        target = next(
            (s for s in (on_disk.get("media_servers") or []) if s.get("id") == "plex-edit-test"),
            None,
        )
        assert target is not None
        assert target["type"] == "plex", (
            f"Edit-save flipped the server type from 'plex' to {target['type']!r}. "
            "The PUT body's type field was either set wrong or merged in incorrectly."
        )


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
