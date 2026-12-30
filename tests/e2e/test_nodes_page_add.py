"""E2E: adding a node, and what the Nodes page does when a request fails."""

from __future__ import annotations

import re

import pytest
from playwright.sync_api import Page, expect

from media_preview_generator.nodes.client import unreachable_advice
from tests.e2e._nodes_page import (
    APP_VERSION,
    CHANGED_ELSEWHERE,
    KEY_ACCEPTED,
    KEY_REFUSED,
    Held,
    NodesApi,
    _four_nodes,
    _health,
    _library,
    _node,
    _node_tab,
    _open_node,
    _open_nodes,
    _probe_info,
)

from ._helpers import (
    open_add_node_by_address,
)
from ._mocks import _fulfill_json, save_evidence


@pytest.mark.e2e
class TestAddNode:
    def test_closing_the_dialog_gives_focus_back_to_add_node(self, authed_page: Page, app_url: str) -> None:
        """Opened from code, it gave focus back to the page itself: Tab started again from the top."""
        _open_nodes(authed_page, app_url, _four_nodes()[:1])
        open_add_node_by_address(authed_page)
        authed_page.keyboard.press("Escape")
        expect(authed_page.locator("#addNodeModal")).to_be_hidden(timeout=5000)
        expect(authed_page.locator("#nodesAddBtn")).to_be_focused()

    @pytest.mark.parametrize("via", ["next_button", "enter_in_key"])
    def test_going_to_step_2_puts_the_cursor_in_its_first_field(
        self, authed_page: Page, app_url: str, via: str
    ) -> None:
        """Step 1's focused field or Next button hid under the focus, which fell to the page: Esc did nothing."""
        page = authed_page
        _open_nodes(page, app_url, [])
        modal = open_add_node_by_address(page)
        page.locator("#addNodeUrl").fill("http://nas.lan:9494")
        page.locator("#addNodeKey").fill("secret-key")
        page.locator("#addNodeConnect").click()
        expect(page.locator("#addNodeProbe")).to_contain_text("Connected")
        page.locator("#addNodeNext" if via == "next_button" else "#addNodeKey").focus()

        page.keyboard.press("Enter")

        expect(page.locator("#addNodeStep2")).to_be_visible()
        expect(page.locator("#addNodeStep2 .nd-app").first).to_be_focused()
        page.keyboard.press("Escape")
        expect(modal).to_be_hidden(timeout=5000)

    def test_connect_save_test_access_use_suggestion_and_save(self, authed_page: Page, app_url: str) -> None:
        page = authed_page
        api = _open_nodes(page, app_url, _four_nodes()[:1])
        modal = open_add_node_by_address(page)
        expect(page.locator("#addNodeStepLabel")).to_have_text("Step 1 of 2")
        page.locator("#addNodeName").fill("nas")
        page.locator("#addNodeUrl").fill("http://nas.lan:9494")
        page.locator("#addNodeKey").fill("secret-key")
        expect(page.locator("#addNodeUrl")).to_have_attribute("placeholder", "http://host.lan:9494")
        expect(page.locator("#addNodeKey")).to_have_attribute("type", "password")

        page.locator("#addNodeConnect").click()

        probe = page.locator("#addNodeProbe")
        expect(probe).to_contain_text("Connected")
        expect(probe).to_contain_text(f"version {APP_VERSION} · same as this app")
        expect(probe).to_contain_text("GPU0 · Quadro P5000 · test decode ✓")
        expect(probe).to_contain_text("24 CPU cores")
        expect(probe).to_contain_text("41 GB free temp")
        expect(probe).to_contain_text("CPU on this GPU")
        expect(probe).to_contain_text("Vulkan reports no hardware GPU")
        assert api.bodies("POST", "/nodes/probe") == [{"url": "http://nas.lan:9494", "key": "secret-key"}]
        assert not api.bodies("POST", "/nodes"), "Connect must not save"

        next_btn = page.locator("#addNodeNext")
        expect(next_btn).to_have_text("Next: where it sees your media →")
        next_btn.click()

        expect(page.locator("#addNodeStep2")).to_be_visible()
        assert api.bodies("POST", "/nodes") == [
            {"name": "nas", "url": "http://nas.lan:9494", "key": "secret-key", "path_mappings": []}
        ]
        expect(page.locator("#addNodeStepLabel")).to_have_text("Step 2 of 2")
        expect(modal.locator(".nd-map-head h3")).to_have_text("Where nas sees your media")
        expect(page.locator("#addNodeCancel")).to_have_text("Finish later")
        # Pre-filled from the probe's suggested rows.
        editor = page.locator("#addNodeMappings")
        expect(editor.locator(".nd-app").first).to_have_value("/data/TV Shows")
        expect(editor.locator(".nd-node").first).to_have_value("/mnt/nas/tv")
        editor.locator(".nd-add-row").click()
        editor.locator(".nd-app").nth(1).fill("/data/Movies")
        editor.locator(".nd-node").nth(1).fill("/mnt/nas/Movies")

        api.test_answers = [
            {
                "libraries": [
                    _library("Movies", "/data/Movies", True, "/mnt/nas/Movies"),
                    _library(
                        "TV Shows",
                        "/data/TV Shows",
                        False,
                        "/mnt/nas/tv",
                        nearby={"/mnt/nas": ["Movies", "TV Shows", "downloads"]},
                        suggestion={"from": "/mnt/nas/tv", "to": "/mnt/nas/TV Shows"},
                    ),
                ]
            },
            {
                "libraries": [
                    _library("Movies", "/data/Movies", True, "/mnt/nas/Movies"),
                    _library("TV Shows", "/data/TV Shows", True, "/mnt/nas/TV Shows"),
                ]
            },
        ]
        editor.locator(".nd-test").click()

        rows = editor.locator(".nd-map-row")
        expect(rows.nth(0).locator(".nd-chip-slot")).to_have_text("✗ TV Shows 0/3")
        expect(rows.nth(1).locator(".nd-chip-slot")).to_have_text("✓ Movies 3/3")
        card = editor.locator('.nd-fail[data-library="TV Shows"]')
        expect(card).to_contain_text("TV Shows: not found on the node.")
        expect(card).to_contain_text("Tried /mnt/nas/tv/file0.mkv")
        expect(card).to_contain_text("Folders the node does see under /mnt/nas:")
        expect(card.locator(".pill")).to_have_text(["Movies", "TV Shows", "downloads"])
        assert api.bodies("POST", "/nodes/n-new/test-access") == [
            {
                "path_mappings": [
                    {"app_prefix": "/data/TV Shows", "node_prefix": "/mnt/nas/tv"},
                    {"app_prefix": "/data/Movies", "node_prefix": "/mnt/nas/Movies"},
                ]
            }
        ]
        save_evidence(modal.locator(".modal-content"), "nodes-add-step2-failed-library.png")

        with page.expect_response(lambda r: r.url.endswith("/test-access")):
            card.locator(".nd-use").click()

        expect(editor.locator(".nd-node").first).to_have_value("/mnt/nas/TV Shows")
        expect(rows.nth(0).locator(".nd-chip-slot")).to_have_text("✓ TV Shows 3/3")
        expect(editor.locator(".nd-map-results")).to_contain_text("The node sees every library, same files.")

        page.locator("#addNodeFinish").click()
        expect(modal).to_be_hidden(timeout=5000)
        assert api.bodies("PUT", "/nodes/n-new") == [
            {
                "path_mappings": [
                    {"app_prefix": "/data/TV Shows", "node_prefix": "/mnt/nas/TV Shows"},
                    {"app_prefix": "/data/Movies", "node_prefix": "/mnt/nas/Movies"},
                ],
                "edit_tag": "n-new-1",
            }
        ]
        expect(page.locator("#node-n-new")).to_be_visible()

    @staticmethod
    def _to_step_2(page: Page) -> None:
        page.locator("#addNodeUrl").fill("http://nas.lan:9494")
        page.locator("#addNodeKey").fill("secret-key")
        page.locator("#addNodeConnect").click()
        expect(page.locator("#addNodeProbe")).to_contain_text("Connected")
        page.locator("#addNodeNext").click()
        expect(page.locator("#addNodeStep2")).to_be_visible()

    @pytest.mark.parametrize("close", ["finish_later", "escape"])
    def test_finish_later_that_cannot_save_the_folders_says_so(
        self, authed_page: Page, app_url: str, close: str
    ) -> None:
        page = authed_page
        api = _open_nodes(page, app_url, [])
        open_add_node_by_address(page)
        self._to_step_2(page)
        node = api.nodes[-1]
        node["edit_tag"] = "changed-elsewhere"

        if close == "escape":
            page.keyboard.press("Escape")
        else:
            page.locator("#addNodeCancel").click()

        expect(page.locator("#toastTitle")).to_contain_text(f"Couldn't save the folder mappings for {node['name']}")
        expect(page.locator("#toastBody")).to_contain_text(
            f"{CHANGED_ELSEWHERE.rstrip('.')}. The node is saved: add the folders on its Media tab."
        )

    def test_editing_the_address_drops_the_check_under_way(self, authed_page: Page, app_url: str) -> None:
        page = authed_page
        _open_nodes(page, app_url, [])
        held = Held(page, "POST", "/nodes/probe")
        open_add_node_by_address(page)
        page.locator("#addNodeUrl").fill("http://nas.lan:9494")
        page.locator("#addNodeKey").fill("k")
        page.locator("#addNodeConnect").click()
        route = held.wait(page)

        page.locator("#addNodeUrl").fill("http://other.lan:9494")

        expect(page.locator("#addNodeConnect")).to_be_enabled()
        with page.expect_response(lambda r: r.url.endswith("/api/nodes/probe")):
            _fulfill_json(route, {"ok": True, "info": _probe_info()})
        page.wait_for_timeout(400)
        expect(page.locator("#addNodeProbe")).to_be_hidden()
        expect(page.locator("#addNodeNext")).to_be_hidden()

    def test_finish_later_keeps_the_rows_shown_in_step_2(self, authed_page: Page, app_url: str) -> None:
        page = authed_page
        api = _open_nodes(page, app_url, [])
        open_add_node_by_address(page)
        self._to_step_2(page)
        expect(page.locator("#addNodeMappings .nd-app").first).to_have_value("/data/TV Shows")

        with page.expect_response(lambda r: r.request.method == "PUT" and r.url.endswith("/api/nodes/n-new")):
            page.locator("#addNodeCancel").click()

        expect(page.locator("#addNodeModal")).to_be_hidden(timeout=5000)
        assert api.bodies("PUT", "/nodes/n-new") == [
            {"path_mappings": [{"app_prefix": "/data/TV Shows", "node_prefix": "/mnt/nas/tv"}], "edit_tag": "n-new-1"}
        ]

    @pytest.mark.parametrize("close", ["finish_later", "escape"])
    def test_finish_later_with_a_half_filled_row_says_so_instead_of_dropping_every_row(
        self, authed_page: Page, app_url: str, close: str
    ) -> None:
        """A row with one side filled in made Finish later and Esc save nothing, the suggested rows included, without a
        word; Save refuses the same row with "Fill in both paths, or remove the row."."""
        page = authed_page
        api = _open_nodes(page, app_url, [])
        open_add_node_by_address(page)
        self._to_step_2(page)
        editor = page.locator("#addNodeMappings")
        editor.locator(".nd-add-row").click()
        editor.locator(".nd-app").nth(1).fill("/data/Movies")

        if close == "escape":
            page.keyboard.press("Escape")
        else:
            page.locator("#addNodeCancel").click()

        expect(editor.locator(".nd-map-error")).to_have_text("Fill in both paths, or remove the row.")
        expect(editor.locator(".nd-node").nth(1)).to_be_focused()
        expect(page.locator("#addNodeModal")).to_be_visible()
        assert not api.bodies("PUT", "/nodes/n-new")

        editor.locator(".nd-node").nth(1).fill("/mnt/nas/Movies")
        with page.expect_response(lambda r: r.request.method == "PUT" and r.url.endswith("/api/nodes/n-new")):
            page.locator("#addNodeCancel").click()
        expect(page.locator("#addNodeModal")).to_be_hidden(timeout=5000)
        assert api.bodies("PUT", "/nodes/n-new") == [
            {
                "path_mappings": [
                    {"app_prefix": "/data/TV Shows", "node_prefix": "/mnt/nas/tv"},
                    {"app_prefix": "/data/Movies", "node_prefix": "/mnt/nas/Movies"},
                ],
                "edit_tag": "n-new-1",
            }
        ]

    def test_step_2_with_servers_but_no_libraries_says_to_refresh_them(self, authed_page: Page, app_url: str) -> None:
        page = authed_page
        api = _open_nodes(page, app_url, [])
        api.probe_answer["info"]["suggested_path_mappings"] = []
        api.probe_answer["info"]["media_setup"] = {"servers": 1, "libraries": 0}
        open_add_node_by_address(page)
        self._to_step_2(page)

        note = page.locator("#addNodeMappings .nd-map-note")
        expect(note).to_contain_text("No server has libraries loaded yet. Refresh libraries on Servers first.")
        expect(note.get_by_role("link", name="Refresh libraries on Servers")).to_have_attribute("href", "/servers")
        expect(page.locator("#addNodeMappings")).not_to_contain_text("Add a media server")

    def test_plex_database_node_skips_the_media_step(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, [])
        modal = open_add_node_by_address(authed_page)
        api.probe_answer = {
            "ok": True,
            "info": {
                **_probe_info(roles=["plex_db"]),
                "worker": None,
                "version_match": None,
                "suggested_path_mappings": [],
            },
        }
        api.probe_answer["info"]["plex_db"] = {"config_dir": "C:\\Plex", "db_present": True}
        authed_page.locator("#addNodeUrl").fill("http://pc:9494")
        authed_page.locator("#addNodeKey").fill("k")
        authed_page.locator("#addNodeConnect").click()
        expect(authed_page.locator("#addNodeProbe")).to_contain_text("✓ Database found")
        # The node's own name fills an empty Name field.
        expect(authed_page.locator("#addNodeName")).to_have_value("tower")
        expect(authed_page.locator("#addNodeStepLabel")).to_have_text("")
        expect(authed_page.locator("#addNodeNext")).to_have_text("Add node")

        authed_page.locator("#addNodeNext").click()

        expect(modal).to_be_hidden(timeout=5000)
        assert api.bodies("POST", "/nodes")[0]["name"] == "tower"
        assert not [c for c in api.calls if c[1].endswith("/test-access")]

    def test_a_container_id_for_a_name_gives_way_to_the_address(self, authed_page: Page, app_url: str) -> None:
        # A container started without NODE_NAME reports Docker's hostname: the container id.
        api = _open_nodes(authed_page, app_url, [])
        open_add_node_by_address(authed_page)
        info = _probe_info()
        info["node"]["name"] = "3f2a9c1b7d4e"
        api.probe_answer = {"ok": True, "info": info}
        authed_page.locator("#addNodeUrl").fill("http://gpu-box.lan:9494")
        authed_page.locator("#addNodeKey").fill("k")
        authed_page.locator("#addNodeConnect").click()
        expect(authed_page.locator("#addNodeName")).to_have_value("gpu-box.lan")

    def test_version_mismatch_warns_update_needed(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, [])
        open_add_node_by_address(authed_page)
        api.probe_answer = {"ok": True, "info": _probe_info(version="5.1.0", version_match=False)}
        authed_page.locator("#addNodeUrl").fill("http://nas:9494")
        authed_page.locator("#addNodeKey").fill("k")
        authed_page.locator("#addNodeConnect").click()
        probe = authed_page.locator("#addNodeProbe")
        expect(probe.locator(".pill.warn").first).to_have_text("Update needed")
        expect(probe).to_contain_text(f"version 5.1.0; this app is {APP_VERSION}")

    @pytest.mark.parametrize(
        ("kind", "text"),
        [
            (
                "auth",
                "Key refused. Copy the key again from the node's log (Docker) or node.json (Windows and macOS, where the installer also prints it), or use the NODE_KEY (or AGENT_TOKEN) you set.",
            ),
            ("unreachable", "Nothing answered at this address. Check the address and port"),
            ("protocol", "not as a node this app can use. Update the node"),
            ("request", "didn't accept the request"),
        ],
    )
    def test_probe_errors_are_plain_words(self, authed_page: Page, app_url: str, kind: str, text: str) -> None:
        api = _open_nodes(authed_page, app_url, [])
        open_add_node_by_address(authed_page)
        error = {"kind": kind, "message": "raw detail"}
        if kind == "unreachable":
            error["advice"] = unreachable_advice("", "http://nas:9494")
        api.probe_answer = {"ok": False, "error": error}
        authed_page.locator("#addNodeUrl").fill("http://nas:9494")
        authed_page.locator("#addNodeKey").fill("k")
        authed_page.locator("#addNodeConnect").click()
        expect(authed_page.locator("#addNodeError")).to_contain_text(text)
        expect(authed_page.locator("#addNodeNext")).to_be_hidden()

    @pytest.mark.parametrize(
        ("url", "kind", "reason", "text"),
        [
            (
                "http://nas:9494",
                "protocol",
                "this_app",
                "This address is this app itself, not a node. Use the address of the machine running the node, with the "
                "node's port (9494 unless the installer printed another or you set NODE_PORT).",
            ),
            (
                "http://nas:8080",
                "protocol",
                "other_app",
                "This address is another copy of this app, not a node. Run that machine as a node (MODE=node) and use the "
                "node's port (9494 unless the installer printed another or you set NODE_PORT).",
            ),
            ("http://nas:80", "protocol", "web_page", "This address answers with a web page, not a node."),
            ("http://nas:8096", "protocol", "not_a_node", "Something else answers at this address, not a node."),
            ("https://nas:9494", "unreachable", "tls", "It doesn't answer over https."),
            (
                "https://nas.lan",
                "unreachable",
                "tls_certificate",
                "It answers over https, but this app doesn't trust its certificate",
            ),
            ("https://nas:9494", "unreachable", "timeout", "No answer over https in time."),
            ("http://nass.lan:9494", "unreachable", "dns", "Can't find nass.lan."),
            ("http://nas:9495", "unreachable", "refused", "Nothing is listening on that port."),
            (
                "http://proxy.lan/node",
                "unreachable",
                "rate_limited",
                "holding back requests from this address after too many wrong keys. Wait a minute",
            ),
        ],
        ids=[
            "this-app",
            "other-app",
            "web-page",
            "not-a-node",
            "https",
            "https-certificate",
            "https-timeout",
            "dns",
            "refused",
            "rate-limited",
        ],
    )
    def test_probe_errors_say_what_to_check(
        self, authed_page: Page, app_url: str, url: str, kind: str, reason: str, text: str
    ) -> None:
        api = _open_nodes(authed_page, app_url, [])
        open_add_node_by_address(authed_page)
        error = {"kind": kind, "message": "raw detail", "reason": reason}
        if kind == "unreachable":
            # The app sends what to check with the error; the page shows it as sent.
            error["advice"] = unreachable_advice(reason, url)
        api.probe_answer = {"ok": False, "error": error}
        authed_page.locator("#addNodeUrl").fill(url)
        authed_page.locator("#addNodeKey").fill("k")
        authed_page.locator("#addNodeConnect").click()
        expect(authed_page.locator("#addNodeError")).to_contain_text(text)
        expect(authed_page.locator("#addNodeError")).not_to_contain_text("Update the node")

    def test_a_node_on_another_protocol_names_both_versions(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, [])
        open_add_node_by_address(authed_page)
        message = f"This node runs version 9.10.0 and this app runs {APP_VERSION}, and they don't speak the same node"
        api.probe_answer = {"ok": False, "error": {"kind": "protocol", "message": message, "node_version": "9.10.0"}}
        authed_page.locator("#addNodeUrl").fill("http://nas:9494")
        authed_page.locator("#addNodeKey").fill("k")
        authed_page.locator("#addNodeConnect").click()
        expect(authed_page.locator("#addNodeError")).to_contain_text(message)

    def test_missing_fields_are_flagged_inline(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, [])
        open_add_node_by_address(authed_page)
        authed_page.locator("#addNodeConnect").click()
        expect(authed_page.locator("#addNodeUrl")).to_have_class("form-control font-monospace is-invalid")
        expect(authed_page.locator("#addNodeError")).to_contain_text("Enter the node's address")
        assert not api.bodies("POST", "/nodes/probe")

    def test_already_added_node_is_named(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, [])
        open_add_node_by_address(authed_page)
        api.create_answer = (409, {"error": "already added", "node_id": "n-tower", "name": "tower"})
        authed_page.locator("#addNodeUrl").fill("http://nas:9494")
        authed_page.locator("#addNodeKey").fill("k")
        authed_page.locator("#addNodeConnect").click()
        authed_page.locator("#addNodeNext").click()
        expect(authed_page.locator("#addNodeError")).to_contain_text('This node is already added as "tower"')
        expect(authed_page.locator("#addNodeStep1")).to_be_visible()

    def test_probe_of_a_node_already_added_says_so_before_saving(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, [])
        open_add_node_by_address(authed_page)
        api.probe_answer = {"ok": True, "info": {**_probe_info(), "already_added": {"id": "n-1", "name": "tower"}}}
        authed_page.locator("#addNodeUrl").fill("http://nas:9494")
        authed_page.locator("#addNodeKey").fill("k")
        authed_page.locator("#addNodeConnect").click()
        expect(authed_page.locator("#addNodeError")).to_contain_text('This node is already added as "tower"')
        expect(authed_page.locator("#addNodeNext")).to_be_hidden()
        assert not api.bodies("POST", "/nodes")


@pytest.mark.e2e
class TestNodesFailuresAndShortcuts:
    def test_an_unreachable_app_says_what_to_do(self, authed_page: Page, app_url: str) -> None:
        authed_page.route("**/api/nodes**", lambda r: r.abort())

        authed_page.goto(f"{app_url}/nodes")

        expect(authed_page.locator("#nodeList .alert-danger")).to_have_text(
            "The app didn't answer. Check that it's running and that you can reach it."
        )

    def test_a_first_load_that_fails_says_so(self, authed_page: Page, app_url: str) -> None:
        api = NodesApi(authed_page, _four_nodes())
        api.failures["list"] = (500, {})

        authed_page.goto(f"{app_url}/nodes")

        expect(authed_page.locator("#nodeList .alert-danger")).to_have_text("Couldn't load nodes (HTTP 500)")

    def test_setup_health_that_fails_offers_a_retry_that_reads_it_again(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, _four_nodes())
        api.failures["health"] = (500, {})
        _open_node(authed_page, "n-tower")
        pane = _node_tab(authed_page, "health")
        expect(pane).to_contain_text("Couldn't check this node (HTTP 500)")
        del api.failures["health"]
        api.health_answer = _health(KEY_ACCEPTED)

        pane.locator(".nd-health-retry").click()

        expect(pane).to_contain_text("The node accepts this app's key")
        expect(pane.locator(".nd-health-retry")).to_have_count(0)

    def test_a_key_check_that_fails_saves_nothing(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, _four_nodes())
        api.failures["probe"] = (500, {})
        _open_node(authed_page, "n-tower")
        _node_tab(authed_page, "settings")
        authed_page.locator("#nodeSetKey").fill("another-key")

        authed_page.locator("#nodeSettingsSave").click()

        expect(authed_page.locator("#nodeSettingsResult")).to_have_text("Couldn't check the key (HTTP 500)")
        assert not api.bodies("PUT", "/nodes/n-tower")

    @pytest.mark.parametrize("field", ["#nodeSetName", "#nodeSetUrl", "#nodeSetKey"])
    def test_an_empty_setting_is_flagged_and_nothing_is_sent(self, authed_page: Page, app_url: str, field: str) -> None:
        api = _open_nodes(authed_page, app_url, _four_nodes())
        _open_node(authed_page, "n-tower")
        _node_tab(authed_page, "settings")
        authed_page.locator(field).fill("")

        authed_page.locator("#nodeSettingsSave").click()

        expect(authed_page.locator("#nodeSettingsResult")).to_have_text("Name, address and key are all needed.")
        expect(authed_page.locator(field)).to_have_class(re.compile(r"\bis-invalid\b"))
        assert not api.bodies("PUT", "/nodes/n-tower")
        assert not api.bodies("POST", "/nodes/probe")

    def test_a_refused_save_of_the_mappings_in_step_2_says_why(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, [])
        open_add_node_by_address(authed_page)
        TestAddNode._to_step_2(authed_page)
        api.nodes[-1]["edit_tag"] = "changed-elsewhere"

        authed_page.locator("#addNodeFinish").click()

        expect(authed_page.locator("#addNodeSaveError")).to_have_text(CHANGED_ELSEWHERE)
        expect(authed_page.locator("#addNodeModal")).to_be_visible()

    def test_a_setup_health_fix_with_a_suggestion_edits_the_row_and_tests_it(
        self, authed_page: Page, app_url: str
    ) -> None:
        node = _node("n-nuc", "nuc", path_mappings=[{"app_prefix": "/data/Movies", "node_prefix": "/mnt/media"}])
        api = _open_nodes(authed_page, app_url, [node])
        api.health_answer = _health(
            {
                **KEY_REFUSED,
                "fix_tab": "media",
                "fix_label": "Use the suggested path",
                "suggestion": {"from": "/mnt/media", "to": "/mnt/media/Movies", "app_root": "/data/Movies"},
            }
        )
        _open_node(authed_page, "n-nuc")
        pane = _node_tab(authed_page, "health")

        with authed_page.expect_response(lambda r: r.url.endswith("/test-access")):
            pane.locator(".nd-health-fix").click()

        expect(authed_page.locator("#node-tab-media .nd-node")).to_have_value("/mnt/media/Movies")
        assert api.bodies("POST", "/test-access")[-1] == {
            "path_mappings": [{"app_prefix": "/data/Movies", "node_prefix": "/mnt/media/Movies"}]
        }

    def test_a_setup_health_fix_that_asks_for_test_access_runs_it(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, _four_nodes())
        api.health_answer = _health(
            {**KEY_REFUSED, "fix_tab": "media", "fix_label": "Test access", "fix_action": "test_access"}
        )
        _open_node(authed_page, "n-tower")
        pane = _node_tab(authed_page, "health")

        with authed_page.expect_response(lambda r: r.url.endswith("/test-access")):
            pane.locator(".nd-health-fix").click()

        expect(authed_page.locator("#node-tab-media")).to_be_visible()
        assert len(api.bodies("POST", "/test-access")) == 1

    def test_the_add_address_opens_the_add_dialog(self, authed_page: Page, app_url: str) -> None:
        _open_nodes(authed_page, app_url, _four_nodes(), path="/nodes#add")

        expect(authed_page.locator("#addNodeModal")).to_be_visible()
