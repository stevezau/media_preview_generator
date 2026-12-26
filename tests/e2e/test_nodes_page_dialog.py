"""E2E: the node dialog."""

from __future__ import annotations

import re
import time

import pytest
from playwright.sync_api import Page, expect

from tests.e2e._nodes_page import (
    CHANGED_ELSEWHERE,
    KEY_ACCEPTED,
    KEY_REFUSED,
    Held,
    NodesApi,
    _card_button,
    _four_nodes,
    _health,
    _library,
    _log,
    _node,
    _node_tab,
    _open_node,
    _open_nodes,
    _probe_info,
)

from ._mocks import _fulfill_json
from .conftest import accept_app_confirm


def _focus_in_dialog(page: Page, modal_id: str) -> bool:
    """Whether focus is inside the dialog: on the page behind it, Esc no longer closes it."""
    return page.evaluate("(id) => !!(document.activeElement && document.activeElement.closest('#' + id))", modal_id)


@pytest.mark.e2e
class TestNodeDialog:
    def test_overview_shows_hardware_and_rescans_gpus(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, _four_nodes())
        _open_node(authed_page, "n-tower")
        _node_tab(authed_page, "overview")
        overview = authed_page.locator("#nodeOverview")
        expect(overview).to_contain_text("✓ Ready")
        expect(overview).to_contain_text("same as this app")
        expect(overview).to_contain_text("24 cores · load 3.1")
        expect(overview).to_contain_text("40 GB free of 64 GB")
        expect(overview).to_contain_text("2 files running")
        expect(authed_page.locator("#nodeGpuList")).to_contain_text("Quadro P5000")
        expect(authed_page.locator("#nodeGpuList")).to_contain_text("✓ Working")

        authed_page.locator("#nodeRescanGpus").click()

        expect(authed_page.locator("#nodeRescanResult")).to_have_text("Found 1 working GPU")
        expect(authed_page.locator("#nodeGpuList")).to_contain_text("RTX 4070")
        assert api.bodies("POST", "/nodes/n-tower/rescan-gpus") == [None]

    @pytest.mark.parametrize("state", ["offline", "duplicate"])
    def test_a_node_not_answering_as_itself_shows_its_gpus_without_saying_they_work(
        self, authed_page: Page, app_url: str, state: str
    ) -> None:
        """An offline node's Overview said its last answer's GPU was "✓ Working", with Rescan GPUs ready to press."""
        nodes = _four_nodes()
        nodes[3]["state"] = state
        _open_nodes(authed_page, app_url, nodes)
        _open_node(authed_page, "n-old")
        gpus = authed_page.locator("#nodeGpuList")
        expect(gpus).to_contain_text("GTX 1650")
        expect(gpus).not_to_contain_text("Working")
        expect(authed_page.locator("#nodeRescanGpus")).to_be_disabled()

    @pytest.mark.parametrize(
        ("vulkan_ok", "shown"), [(True, True), (False, False)], ids=["vulkan-fine", "vulkan-already-says"]
    )
    def test_a_saved_nodes_gpu_says_when_credits_text_runs_on_the_cpu(
        self, authed_page: Page, app_url: str, vulkan_ok: bool, shown: bool
    ) -> None:
        nodes = _four_nodes()
        nodes[3].update(state="ready", reason="", last_seen=time.time() - 2)
        nodes[3]["gpus"] = [
            {
                **nodes[3]["gpus"][0],
                "vulkan": {"ok": vulkan_ok, "title": "", "why": "", "fix": ""},
                "credit_text": {"on_gpu": False, "reason": "Text read on this GPU was not accurate"},
            }
        ]
        _open_nodes(authed_page, app_url, nodes)
        _open_node(authed_page, "n-old")

        gpus = authed_page.locator("#nodeGpuList")
        expect(gpus).to_contain_text("GTX 1650")
        line = gpus.get_by_text("Credits text: CPU")
        expect(line).to_have_count(1 if shown else 0)
        if shown:
            expect(gpus).to_contain_text("Text read on this GPU was not accurate")

    def test_rescan_is_ready_again_once_the_node_answers(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, _four_nodes())
        _open_node(authed_page, "n-old")
        expect(authed_page.locator("#nodeRescanGpus")).to_be_disabled()
        api.nodes[3] = {**api.nodes[3], "state": "ready", "reason": "", "last_seen": time.time() - 2}
        authed_page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        expect(authed_page.locator("#nodeGpuList")).to_contain_text("✓ Working")
        expect(authed_page.locator("#nodeRescanGpus")).to_be_enabled()

    def test_a_poll_keeps_the_focus_on_the_overview_so_esc_still_closes_the_dialog(
        self, authed_page: Page, app_url: str
    ) -> None:
        """Every poll rewrote the Overview under the focused link: focus fell to the page and Esc did nothing."""
        api = _open_nodes(authed_page, app_url, _four_nodes())
        _open_node(authed_page, "n-nuc")
        _node_tab(authed_page, "overview")
        link = authed_page.locator("#nodeOverview a", has_text="Add it to a worker group")
        link.focus()
        api.nodes[2] = {**api.nodes[2], "cpu": {**api.nodes[2]["cpu"], "load1": 2.5}}

        authed_page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")

        expect(authed_page.locator("#nodeOverview")).to_contain_text("load 2.5")
        expect(link).to_be_focused()
        authed_page.keyboard.press("Escape")
        expect(authed_page.locator("#nodeModal")).to_be_hidden(timeout=5000)

    @pytest.mark.parametrize(
        ("status", "toast"),
        [(404, "tower was removed"), (502, "tower didn't answer")],
        ids=["removed", "unreachable"],
    )
    def test_a_late_rescan_answer_stays_out_of_the_next_nodes_dialog(
        self, authed_page: Page, app_url: str, status: int, toast: str
    ) -> None:
        page = authed_page
        _open_nodes(page, app_url, _four_nodes())
        held = Held(page, "POST", "/n-tower/rescan-gpus")
        _open_node(page, "n-tower")
        _node_tab(page, "overview")
        page.locator("#nodeRescanGpus").click()
        route = held.wait(page)
        page.locator("#nodeModal .btn-close").first.click()
        expect(page.locator("#nodeModal")).to_be_hidden()
        _open_node(page, "n-nuc")

        _fulfill_json(route, {"error": "tower didn't answer"}, status)

        expect(page.locator("#toastBody")).to_contain_text(toast)
        expect(page.locator("#nodeModal")).to_be_visible()
        expect(page.locator("#nodeRescanResult")).to_have_text("")
        expect(page.locator("#nodeRescanGpus")).to_be_enabled()

    def test_a_shown_rescan_result_is_gone_on_the_next_node(self, authed_page: Page, app_url: str) -> None:
        page = authed_page
        _open_nodes(page, app_url, _four_nodes())
        _open_node(page, "n-tower")
        _node_tab(page, "overview")
        page.locator("#nodeRescanGpus").click()
        expect(page.locator("#nodeRescanResult")).to_have_text("Found 1 working GPU")
        page.locator("#nodeModal .btn-close").first.click()
        expect(page.locator("#nodeModal")).to_be_hidden()

        _open_node(page, "n-nuc")

        expect(page.locator("#nodeRescanResult")).to_have_text("")

    def test_rescan_of_a_node_that_does_not_answer_says_so_in_red(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, _four_nodes())
        api.rescan_answer = (502, {"error": "Couldn't ask tower: http://tower.lan:9494 didn't answer"})
        _open_node(authed_page, "n-tower")
        _node_tab(authed_page, "overview")
        authed_page.locator("#nodeRescanGpus").click()
        result = authed_page.locator("#nodeRescanResult")
        expect(result).to_have_text("Couldn't ask tower: http://tower.lan:9494 didn't answer")
        expect(result).to_have_class("sm-tres bad")

    def test_rescan_does_not_count_a_gpu_that_failed_its_test(self, authed_page: Page, app_url: str) -> None:
        nodes = _four_nodes()
        api = _open_nodes(authed_page, app_url, nodes)
        failed = {"type": "NVIDIA", "device": "cuda:0", "name": "Quadro P5000", "status": "failed"}
        api.rescan_answer = (200, {**nodes[0], "gpus": [failed]})
        _open_node(authed_page, "n-tower")
        _node_tab(authed_page, "overview")
        authed_page.locator("#nodeRescanGpus").click()
        result = authed_page.locator("#nodeRescanResult")
        expect(result).to_have_text("No working GPU found · 1 not working")
        expect(result).to_have_class("sm-tres warn")

    def test_plex_database_node_has_no_media_tab(self, authed_page: Page, app_url: str) -> None:
        _open_nodes(authed_page, app_url, _four_nodes())
        _open_node(authed_page, "n-pc")
        expect(authed_page.locator('#nodeModal [data-tab="media"]')).to_be_hidden()
        expect(authed_page.locator("#nodeGpuSection")).to_be_hidden()

    def test_media_tab_saves_mappings(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, _four_nodes())
        _open_node(authed_page, "n-tower")
        pane = _node_tab(authed_page, "media")
        expect(pane.locator(".nd-node").first).to_have_value("/mnt/nas/Movies")
        pane.locator(".nd-node").first.fill("/mnt/media/Movies")
        expect(authed_page.locator("#nodeMediaResult")).to_have_text("Not saved yet")
        authed_page.locator("#nodeSaveMappings").click()
        expect(authed_page.locator("#nodeMediaResult")).to_have_text("Saved")
        assert api.bodies("PUT", "/nodes/n-tower") == [
            {
                "path_mappings": [{"app_prefix": "/data/Movies", "node_prefix": "/mnt/media/Movies"}],
                "edit_tag": "n-tower-1",
            }
        ]

    def test_a_node_with_no_rows_gets_the_library_folders_suggested(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, [_node("n-nas", "nas")])
        api.suggest_answer = {
            "path_mappings": [{"app_prefix": "/data/Movies", "node_prefix": "/data/Movies"}],
            "media_setup": {"servers": 1, "libraries": 1},
        }
        _open_node(authed_page, "n-nas")
        pane = _node_tab(authed_page, "media")

        expect(pane.locator(".nd-app").first).to_have_value("/data/Movies")
        expect(pane.locator(".nd-node").first).to_have_value("/data/Movies")
        expect(authed_page.locator("#nodeMediaResult")).to_have_text("Suggested from your libraries. Not saved yet")
        # Nothing typed, so closing loses nothing and doesn't ask.
        authed_page.keyboard.press("Escape")
        expect(authed_page.locator("#nodeModal")).to_be_hidden(timeout=5000)
        assert not api.bodies("PUT", "/nodes/n-nas")

    def test_test_access_with_servers_but_no_libraries_says_to_refresh_them(
        self, authed_page: Page, app_url: str
    ) -> None:
        api = _open_nodes(authed_page, app_url, _four_nodes())
        api.test_answers = [{"libraries": [], "media_setup": {"servers": 2, "libraries": 0}}]
        _open_node(authed_page, "n-tower")
        pane = _node_tab(authed_page, "media")
        pane.locator(".nd-test").click()

        note = pane.locator(".nd-map-note")
        expect(note).to_contain_text(
            "No libraries to test yet. No server has libraries loaded yet. Refresh libraries on Servers first."
        )
        expect(note.get_by_role("link", name="Refresh libraries on Servers")).to_have_attribute("href", "/servers")

    def test_closing_the_dialog_gives_focus_back_to_the_nodes_button_even_after_a_poll(
        self, authed_page: Page, app_url: str
    ) -> None:
        """Focus went to the page itself, and a poll replaced the button while the dialog was open."""
        api = _open_nodes(authed_page, app_url, _four_nodes())
        _open_node(authed_page, "n-tower")
        api.nodes[0] = {**api.nodes[0], "busy": 1}
        authed_page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        expect(authed_page.locator("#node-n-tower .nd-chips")).to_contain_text("1 file running")

        authed_page.keyboard.press("Escape")

        expect(authed_page.locator("#nodeModal")).to_be_hidden(timeout=5000)
        expect(authed_page.locator('#node-n-tower [data-act="edit"]')).to_be_focused()

    def test_a_poll_keeps_rows_that_didnt_change_and_the_focus_of_one_that_did(
        self, authed_page: Page, app_url: str
    ) -> None:
        api = _open_nodes(authed_page, app_url, _four_nodes())
        authed_page.evaluate("document.querySelector('#node-n-old')._kept = true")
        authed_page.locator('#node-n-tower [data-act="edit"]').focus()
        api.nodes[0] = {**api.nodes[0], "busy": 1}
        api.nodes[2] = {**api.nodes[2], "reason": "Movies not found at /media/movies"}
        api.nodes.append(_node("n-new", "new-box"))

        authed_page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")

        expect(authed_page.locator("#node-n-tower .nd-chips")).to_contain_text("1 file running")
        expect(authed_page.locator("#node-n-nuc .nd-problem")).to_contain_text("Movies not found at /media/movies")
        expect(authed_page.locator("#node-n-new")).to_be_visible()
        expect(authed_page.locator('#node-n-tower [data-act="edit"]')).to_be_focused()
        # Seen 10 minutes ago both times: nothing on its row changed, so it is the same element.
        assert authed_page.evaluate("document.querySelector('#node-n-old')._kept") is True
        ids = authed_page.locator("#nodeList > .nd-row").evaluate_all("rows => rows.map((r) => r.dataset.id)")
        assert ids == ["n-tower", "n-pc", "n-nuc", "n-old", "n-new"]

    def test_closing_with_unsaved_mappings_asks_first(self, authed_page: Page, app_url: str) -> None:
        _open_nodes(authed_page, app_url, _four_nodes())
        _open_node(authed_page, "n-tower")
        pane = _node_tab(authed_page, "media")
        pane.locator(".nd-node").first.fill("/mnt/media/Movies")
        _node_tab(authed_page, "overview")

        authed_page.keyboard.press("Escape")
        foot = authed_page.locator("#nodeDiscardFoot")
        expect(foot).to_be_visible()
        expect(foot).to_contain_text("Discard the unsaved mappings?")
        expect(authed_page.locator("#node-tab-media")).to_be_visible()
        expect(authed_page.locator("#nodeModal")).to_be_visible()

        authed_page.locator("#nodeKeepEditing").click()
        expect(foot).to_be_hidden()
        expect(pane.locator(".nd-node").first).to_have_value("/mnt/media/Movies")

        authed_page.locator("#nodeModal .btn-close").click()
        authed_page.locator("#nodeDiscardConfirm").click()
        expect(authed_page.locator("#nodeModal")).to_be_hidden(timeout=5000)

    def test_focus_stays_in_the_dialog_after_a_button_finishes(self, authed_page: Page, app_url: str) -> None:
        _open_nodes(authed_page, app_url, _four_nodes())
        _open_node(authed_page, "n-tower")
        _node_tab(authed_page, "overview")
        authed_page.locator("#nodeRescanGpus").click()
        expect(authed_page.locator("#nodeRescanResult")).to_have_text("Found 1 working GPU")
        assert authed_page.evaluate("() => !!document.activeElement.closest('#nodeModal')")
        authed_page.keyboard.press("Escape")
        expect(authed_page.locator("#nodeModal")).to_be_hidden(timeout=5000)

    def test_saving_mappings_that_fix_access_updates_the_setup_health_badge(
        self, authed_page: Page, app_url: str
    ) -> None:
        """The header turned Ready after the save and its Test access, while the Setup Health badge kept its 1."""
        api = _open_nodes(authed_page, app_url, _four_nodes())
        problem = {"id": "node_access_problem", "label": "nuc couldn't see files it was sent", "ok": False}
        api.health_answer = {
            "overall_ok": False,
            "sections": [
                {"id": "node_media_access", "title": "Media access", "checks": [{**problem, "severity": "critical"}]}
            ],
        }
        _open_node(authed_page, "n-nuc")
        badge = authed_page.locator("#nodeHealthTabBadge")
        expect(badge).to_have_text("1")
        pane = _node_tab(authed_page, "media")
        pane.locator(".nd-add-row").click()
        pane.locator(".nd-app").last.fill("/data/TV Shows")
        pane.locator(".nd-node").last.fill("/media/tv")
        api.test_answers = [{"libraries": [_library("TV Shows", "/data/TV Shows", True, "/media/tv")]}]
        api.health_answer = {"overall_ok": True, "sections": []}

        authed_page.locator("#nodeSaveMappings").click()

        expect(pane).to_contain_text("The node sees every library, same files.")
        expect(badge).to_be_hidden()

    @pytest.mark.parametrize(
        "health",
        [_health(KEY_ACCEPTED), _health({**KEY_ACCEPTED, "id": "node_reachable", "label": "nuc answers"}, KEY_REFUSED)],
        ids=["all_good_closed_last", "must_fix_open_then_all_good"],
    )
    def test_shift_tab_on_setup_health_stays_in_the_dialog(self, authed_page: Page, app_url: str, health: dict) -> None:
        """Bootstrap's focus trap sent Shift+Tab to the last bucket's <details>, which can't take focus: the keyboard
        stayed on the page behind the dialog and Esc no longer closed it."""
        api = _open_nodes(authed_page, app_url, [_node("n-nuc", "nuc")])
        api.health_answer = health
        _open_node(authed_page, "n-nuc")
        pane = _node_tab(authed_page, "health")
        expect(pane.locator("details.readiness-bucket[data-tier='ok']")).to_have_count(1)
        authed_page.locator("#nodeModal .btn-close").focus()

        authed_page.keyboard.press("Shift+Tab")

        assert _focus_in_dialog(authed_page, "nodeModal")
        authed_page.keyboard.press("Escape")
        expect(authed_page.locator("#nodeModal")).to_be_hidden(timeout=5000)

    @pytest.mark.parametrize(
        ("fix_tab", "focused"),
        [
            ("settings", "#nodeSetName"),
            ("media", "#node-tab-media .nd-app >> nth=0"),
            ("overview", "#nodeModal"),
        ],
    )
    def test_a_setup_health_fix_on_another_tab_keeps_the_focus_in_the_dialog(
        self, authed_page: Page, app_url: str, fix_tab: str, focused: str
    ) -> None:
        """The clicked Fix hid with its tab and focus fell to the page, where Esc no longer closes the dialog."""
        api = _open_nodes(authed_page, app_url, [_node("n-nuc", "nuc", "key_refused")])
        api.health_answer = _health({**KEY_REFUSED, "fix_tab": fix_tab, "fix_label": "Fix it"})
        _open_node(authed_page, "n-nuc")
        pane = _node_tab(authed_page, "health")
        pane.locator(".nd-health-fix").focus()

        authed_page.keyboard.press("Enter")

        expect(authed_page.locator(f"#node-tab-{fix_tab}")).to_be_visible()
        expect(authed_page.locator(focused)).to_be_focused()
        authed_page.keyboard.press("Escape")
        expect(authed_page.locator("#nodeModal")).to_be_hidden(timeout=5000)

    @pytest.mark.parametrize(
        ("label", "field", "focused"),
        [
            ("Change the key", "key", "#nodeSetKey"),
            ("Type the key again", "key", "#nodeSetKey"),
            ("Check the address", "url", "#nodeSetUrl"),
            ("Open Settings", None, "#nodeSetName"),
        ],
    )
    def test_a_setup_health_fix_focuses_the_field_it_names(
        self, authed_page: Page, app_url: str, label: str, field: str | None, focused: str
    ) -> None:
        """The key and address fixes put the cursor in Name, a field nobody was asked to change."""
        api = _open_nodes(authed_page, app_url, [_node("n-nuc", "nuc", "key_refused")])
        row = {**KEY_REFUSED, "fix_label": label}
        api.health_answer = _health({**row, "fix_field": field} if field else row)
        _open_node(authed_page, "n-nuc")
        pane = _node_tab(authed_page, "health")

        pane.locator(".nd-health-fix").click()

        expect(authed_page.locator("#node-tab-settings")).to_be_visible()
        expect(authed_page.locator(focused)).to_be_focused()

    @pytest.mark.parametrize(
        ("rows", "removed", "focused"),
        [
            (2, 0, ".nd-remove >> nth=0"),
            (2, 1, ".nd-remove >> nth=0"),
            (3, 1, ".nd-remove >> nth=1"),
            (1, 0, ".nd-add-row"),
        ],
        ids=["first_of_two", "last_of_two", "middle_of_three", "only_row"],
    )
    def test_removing_a_mapping_row_gives_the_focus_to_its_neighbour(
        self, authed_page: Page, app_url: str, rows: int, removed: int, focused: str
    ) -> None:
        """The removed row's button took the focus with it, to the page: Esc no longer reached the dialog."""
        _open_nodes(authed_page, app_url, _four_nodes())
        _open_node(authed_page, "n-tower")
        pane = _node_tab(authed_page, "media")
        for _ in range(rows - 1):
            pane.locator(".nd-add-row").click()
        pane.locator(".nd-map-row").nth(removed).locator(".nd-app").fill(f"/data/removed-{removed}")
        pane.locator(".nd-remove").nth(removed).focus()

        authed_page.keyboard.press("Enter")

        expect(pane.locator(".nd-map-row")).to_have_count(max(1, rows - 1))
        expect(pane.locator(f"[value='/data/removed-{removed}']")).to_have_count(0)
        expect(pane.locator(focused)).to_be_focused()
        # Esc reaches the dialog: with an unsaved edit it asks before closing.
        authed_page.keyboard.press("Escape")
        expect(authed_page.locator("#nodeDiscardFoot")).to_be_visible()

    @pytest.mark.parametrize(
        ("tab", "field"),
        [("settings", "#nodeSetUrl"), ("media", "#node-tab-media .nd-node >> nth=0")],
    )
    def test_keep_editing_gives_the_focus_back_to_the_field_being_edited(
        self, authed_page: Page, app_url: str, tab: str, field: str
    ) -> None:
        """The discard bar hid under the focus, which fell to the page: a second Esc did nothing."""
        _open_nodes(authed_page, app_url, _four_nodes())
        _open_node(authed_page, "n-tower")
        _node_tab(authed_page, tab)
        authed_page.locator(field).focus()
        authed_page.keyboard.type("x")
        # Asked from another tab, the bar opens the tab holding the edits.
        _node_tab(authed_page, "overview")
        authed_page.keyboard.press("Escape")
        expect(authed_page.locator("#nodeKeepEditing")).to_be_focused()

        authed_page.keyboard.press("Enter")

        expect(authed_page.locator("#nodeDiscardFoot")).to_be_hidden()
        expect(authed_page.locator(field)).to_be_focused()
        authed_page.keyboard.press("Escape")
        expect(authed_page.locator("#nodeDiscardFoot")).to_be_visible()

    def test_saving_the_right_key_clears_the_setup_health_badge(self, authed_page: Page, app_url: str) -> None:
        """The header turned Ready after the save, while the Setup Health badge kept its red 1 and its pane still said
        the key was refused, until the dialog was opened again."""
        api = _open_nodes(authed_page, app_url, [_node("n-nuc", "nuc", "key_refused", reason="nuc refused the key.")])
        api.health_answer = _health(KEY_REFUSED)
        _open_node(authed_page, "n-nuc")
        badge = authed_page.locator("#nodeHealthTabBadge")
        expect(badge).to_have_text("1")
        _node_tab(authed_page, "settings")
        api.nodes[0].update(state="ready", reason="")
        api.health_answer = _health(KEY_ACCEPTED)

        authed_page.locator("#nodeSetKey").fill("the-right-key-1234567890")
        authed_page.locator("#nodeSettingsSave").click()

        expect(authed_page.locator("#nodeSettingsResult")).to_have_text("Saved")
        expect(badge).to_have_class("sm-nb d-none")
        expect(authed_page.locator("#nodeHealthBody")).to_contain_text("The node accepts this app's key")

    def test_a_poll_that_changes_the_nodes_state_reads_setup_health_again(
        self, authed_page: Page, app_url: str
    ) -> None:
        """A key fixed on the node's side: the header turned Ready on the next poll, its badge kept the old count."""
        api = _open_nodes(authed_page, app_url, [_node("n-nuc", "nuc", "key_refused", reason="nuc refused the key.")])
        api.health_answer = _health(KEY_REFUSED)
        _open_node(authed_page, "n-nuc")
        badge = authed_page.locator("#nodeHealthTabBadge")
        expect(badge).to_have_text("1")
        reads = len(api.bodies("GET", "/nodes/n-nuc/health"))
        api.nodes[0].update(state="ready", reason="")
        api.health_answer = _health(KEY_ACCEPTED)

        authed_page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")

        expect(authed_page.locator("#nodeModalState")).to_contain_text("Ready")
        expect(badge).to_have_class("sm-nb d-none")
        assert len(api.bodies("GET", "/nodes/n-nuc/health")) == reads + 1
        # A poll that finds the same state doesn't check again. The new name is drawn in the same step that would
        # send the check, so once it shows, one round trip to the page has delivered any request made.
        api.nodes[0]["name"] = "nuc-renamed"
        authed_page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        expect(authed_page.locator("#nodeModalName")).to_have_text("nuc-renamed")
        authed_page.evaluate("1")
        assert len(api.bodies("GET", "/nodes/n-nuc/health")) == reads + 1

    @pytest.mark.parametrize(
        ("state", "text"),
        [
            ("ready", "No GPU found. CPU work still runs on this node."),
            ("gpu_lost", "No GPU found. CPU work still runs on this node."),
            ("offline", "No GPU found."),
            ("connecting", "No GPU found."),
            ("disabled", "No GPU found."),
            ("update_needed", "No GPU found."),
            ("no_ffmpeg", "No GPU found."),
            ("temp_problem", "No GPU found."),
            ("key_refused", "No GPU found."),
            ("duplicate", "No GPU found."),
            ("access_problem", "No GPU found."),
        ],
    )
    def test_a_node_without_a_gpu_says_cpu_work_runs_only_when_it_gets_work(
        self, authed_page: Page, app_url: str, state: str, text: str
    ) -> None:
        """Beside "Offline", "Turned off" or "FFmpeg missing", "CPU work still runs on this node" wasn't true."""
        _open_nodes(authed_page, app_url, [_node("n-nuc", "nuc", state, enabled=state != "disabled")])
        _open_node(authed_page, "n-nuc")
        _node_tab(authed_page, "overview")
        expect(authed_page.locator("#nodeGpuList")).to_have_text(text)

    def test_closing_with_unsaved_settings_asks_first(self, authed_page: Page, app_url: str) -> None:
        _open_nodes(authed_page, app_url, _four_nodes())
        _open_node(authed_page, "n-tower")
        _node_tab(authed_page, "settings")
        authed_page.locator("#nodeSetName").fill("tower-2")
        authed_page.keyboard.press("Escape")
        expect(authed_page.locator("#nodeDiscardFoot")).to_contain_text("Discard the unsaved settings?")
        expect(authed_page.locator("#nodeModal")).to_be_visible()

    def test_saved_mappings_close_without_asking_and_are_tested(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, _four_nodes())
        _open_node(authed_page, "n-tower")
        pane = _node_tab(authed_page, "media")
        pane.locator(".nd-node").first.fill("/mnt/media/Movies")
        with authed_page.expect_response(lambda r: r.url.endswith("/test-access")):
            authed_page.locator("#nodeSaveMappings").click()
        assert api.bodies("POST", "/nodes/n-tower/test-access") == [
            {"path_mappings": [{"app_prefix": "/data/Movies", "node_prefix": "/mnt/media/Movies"}]}
        ]
        authed_page.keyboard.press("Escape")
        expect(authed_page.locator("#nodeModal")).to_be_hidden(timeout=5000)
        expect(authed_page.locator("#nodeDiscardFoot")).to_be_hidden()

    def test_use_this_edits_the_row_of_the_library_it_was_suggested_for(self, authed_page: Page, app_url: str) -> None:
        """Two rows can share one node folder, so Use this can't take the first row whose node path equals ``from``."""
        # Both libraries pointed at the node's media root: the natural mistake, and the one a real node can list.
        node = _node(
            "n-tower",
            "tower",
            path_mappings=[
                {"app_prefix": "/data/TV", "node_prefix": "/mnt/media"},
                {"app_prefix": "/data/Movies", "node_prefix": "/mnt/media"},
            ],
        )
        api = _open_nodes(authed_page, app_url, [node])
        _open_node(authed_page, "n-tower")
        pane = _node_tab(authed_page, "media")
        listing = {"/mnt/media": ["Movies", "TV"]}
        api.test_answers = [
            {
                "libraries": [
                    _library("TV", "/data/TV", False, "/mnt/media", nearby=listing,
                             suggestion={"from": "/mnt/media", "to": "/mnt/media/TV"}),
                    _library("Movies", "/data/Movies", False, "/mnt/media", nearby=listing,
                             suggestion={"from": "/mnt/media", "to": "/mnt/media/Movies"}),
                ]
            },
            {"libraries": []},
        ]  # fmt: skip
        pane.locator(".nd-test").click()
        card = pane.locator('.nd-fail[data-library="Movies"]')
        expect(card).to_be_visible()

        with authed_page.expect_response(lambda r: r.url.endswith("/test-access")):
            card.locator(".nd-use").click()

        expect(pane.locator(".nd-node").nth(1)).to_have_value("/mnt/media/Movies")
        expect(pane.locator(".nd-node").nth(0)).to_have_value("/mnt/media")

    def test_a_row_for_the_whole_disk_gets_its_library_chips(self, authed_page: Page, app_url: str) -> None:
        node = _node("n-tower", "tower", path_mappings=[{"app_prefix": "/", "node_prefix": "/mnt/app"}])
        api = _open_nodes(authed_page, app_url, [node])
        _open_node(authed_page, "n-tower")
        pane = _node_tab(authed_page, "media")
        api.test_answers = [{"libraries": [_library("Movies", "/data/Movies", True, "/mnt/app/data/Movies")]}]

        pane.locator(".nd-test").click()

        expect(pane.locator(".nd-map-row").nth(0).locator(".nd-chip-slot")).to_have_text("✓ Movies 3/3")
        expect(pane.locator(".nd-map-results .nd-lib-chips")).to_have_count(0)

    def test_libraries_of_the_same_name_on_two_servers_name_their_server(self, authed_page: Page, app_url: str) -> None:
        """Every Plex has its "Films": three chips reading "Films 0/3" can't be told apart."""
        api = _open_nodes(authed_page, app_url, _four_nodes())
        _open_node(authed_page, "n-tower")
        pane = _node_tab(authed_page, "media")
        api.test_answers = [
            {
                "libraries": [
                    _library("Films", "/data/Movies", False, "/mnt/nas/Movies"),
                    {**_library("Films", "/data/Movies2", False, "/mnt/nas/Movies2"), "server": "Lab"},
                    _library("TV Shows", "/data/TV", True, "/mnt/nas/TV"),
                ]
            }
        ]

        pane.locator(".nd-test").click()

        results = pane.locator(".nd-map")
        expect(pane.locator(".nd-fail").first).to_contain_text("Films (Home):")
        expect(pane.locator(".nd-fail").nth(1)).to_contain_text("Films (Lab):")
        expect(results).to_contain_text("✗ Films (Home) 0/3")
        expect(results).to_contain_text("✗ Films (Lab) 0/3")
        # A name only one server uses stays as it is.
        expect(results).to_contain_text("✓ TV Shows 3/3")
        expect(results).not_to_contain_text("TV Shows (Home)")

    def test_an_empty_library_is_not_a_failure(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, _four_nodes())
        _open_node(authed_page, "n-tower")
        pane = _node_tab(authed_page, "media")
        empty = {"server": "Home", "library": "Kids", "app_root": "/data/Movies/Kids", "checked": 0, "ok": False,
                 "files": [], "error": "No video files found near the top of /data/Movies/Kids", "empty": True,
                 "outcome": "empty"}  # fmt: skip
        api.test_answers = [{"libraries": [_library("Movies", "/data/Movies", True, "/mnt/nas/Movies"), empty]}]

        pane.locator(".nd-test").click()

        expect(pane.locator(".nd-chip-slot").first).to_contain_text("Kids: no files to test")
        expect(pane.locator(".nd-map-results")).to_contain_text("The node sees every library, same files.")
        expect(pane.locator(".nd-fail")).to_have_count(0)

    def test_a_library_the_node_doesnt_mount_says_so(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, _four_nodes())
        _open_node(authed_page, "n-tower")
        pane = _node_tab(authed_page, "media")
        reason = (
            "tower doesn't have this library's folder. Mount it on the node, or give each library its own "
            "row and leave this one out, so other workers take its files."
        )
        api.test_answers = [
            {
                "libraries": [
                    _library("Movies", "/data/Movies", True, "/mnt/nas/Movies"),
                    _library("Open Films", "/data/Movies/Open", False, "/mnt/nas/Movies/Open", error=reason),
                ]
            }
        ]

        pane.locator(".nd-test").click()

        card = pane.locator('.nd-fail[data-library="Open Films"]')
        expect(card).to_contain_text(f"Open Films: {reason}")
        expect(card.locator(".nd-use")).to_have_count(0)

    def test_libraries_this_app_cant_open_share_one_neutral_note(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, _four_nodes())
        _open_node(authed_page, "n-tower")
        pane = _node_tab(authed_page, "media")
        skipped = [
            {"server": "Home", "library": f"Synth {i}", "app_root": f"/media/synth{i}", "checked": 0, "ok": False,
             "files": [], "error": f"This app can't open /media/synth{i}", "outcome": "skipped"}
            for i in range(3)
        ]  # fmt: skip
        # A second folder of the same library is one more result, not one more library.
        skipped.append(
            {**skipped[0], "app_root": "/media/synth0-old", "error": "This app can't open /media/synth0-old"}
        )
        api.test_answers = [
            {"libraries": [_library("Movies", "/data/Movies", False, "/mnt/nas/Movies"), *skipped]},
        ]
        pane.locator(".nd-test").click()

        results = pane.locator(".nd-map-results")
        expect(results.locator(".nd-fail")).to_have_count(1)
        expect(results.locator(".nd-fail")).to_contain_text("Movies")
        note = results.locator(".nd-skipped")
        expect(note).to_have_count(1)
        expect(note.locator("summary")).to_have_text("3 libraries skipped: this app can't open them.")
        expect(note.locator("li")).to_have_count(3)
        expect(note.locator("a")).to_have_attribute("href", "/servers")
        expect(results).not_to_contain_text("Synth 0: no files to test")

    def test_a_folder_this_app_cant_read_inside_a_library_is_a_failure(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, _four_nodes())
        _open_node(authed_page, "n-tower")
        pane = _node_tab(authed_page, "media")
        reason = "This app can't open /data/Movies/Disk 2"
        unreadable = {"server": "Home", "library": "Disk 2", "app_root": "/data/Movies/Disk 2", "checked": 0,
                      "ok": False, "files": [], "error": reason, "unreadable": True, "outcome": "unreadable"}  # fmt: skip
        api.test_answers = [{"libraries": [_library("Movies", "/data/Movies", True, "/mnt/nas/Movies"), unreadable]}]

        pane.locator(".nd-test").click()

        results = pane.locator(".nd-map-results")
        expect(results.locator('.nd-fail[data-library="Disk 2"]')).to_contain_text(reason)
        expect(results.locator(".nd-skipped")).to_have_count(0)
        expect(results.locator(".sm-vmsg.ok")).to_have_count(0)
        expect(pane.locator(".nd-chip-slot").first).to_contain_text("✗ Disk 2")

    def test_a_library_with_no_mapping_row_is_a_note_not_a_failure(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, _four_nodes())
        _open_node(authed_page, "n-tower")
        pane = _node_tab(authed_page, "media")
        unmapped = {
            "server": "Home", "library": "Anime", "app_root": "/data/Anime", "mapped": False, "checked": 0,
            "ok": False, "files": [], "error": "Not mapped on tower. Other workers take its files.",
            "outcome": "unmapped",
        }  # fmt: skip
        api.test_answers = [{"libraries": [_library("Movies", "/data/Movies", True, "/mnt/nas/Movies"), unmapped]}]
        pane.locator(".nd-test").click()

        results = pane.locator(".nd-map-results")
        expect(results.locator(".nd-fail")).to_have_count(0)
        expect(results.locator(".sm-vmsg.ok")).to_have_count(1)
        note = results.locator(".nd-skipped")
        expect(note.locator("summary")).to_have_text("1 library is not mapped on this node.")
        expect(note.locator("li")).to_contain_text("Other workers take its files.")

    def test_setup_health_shows_an_informational_failure_as_a_note_not_a_bucket(
        self, authed_page: Page, app_url: str
    ) -> None:
        api = NodesApi(authed_page, _four_nodes())
        note = {
            "id": "node_access_skipped",
            "label": "7 libraries skipped: this app can't open them",
            "ok": False,
            "severity": "info",
            "informational": True,
            "reason": "Home · Synth",
            "help_url": "/servers",
            "help_label": "Fix on Servers",
        }
        passing = {"id": "lib_movies", "label": "Movies visible", "ok": True, "severity": "critical"}
        api.health_answer = {"overall_ok": True, "sections": [{"id": "a", "title": "Media", "checks": [passing, note]}]}
        authed_page.goto(f"{app_url}/nodes")
        _open_node(authed_page, "n-tower")
        _node_tab(authed_page, "health")
        body = authed_page.locator("#nodeHealthBody")
        expect(body.locator(".nd-note")).to_have_text("7 libraries skipped: this app can't open them. Fix on Servers")
        expect(body.locator('.readiness-bucket[data-tier="recommended"]')).to_have_count(0)
        expect(authed_page.locator("#nodeHealthSummary")).to_have_text("✓ All good")

    def test_a_node_that_needs_an_update_links_the_steps(self, authed_page: Page, app_url: str) -> None:
        docs = "https://mediapreviewgenerator.dev/guides/#updating-a-node"
        api = _open_nodes(authed_page, app_url, [_node("n-old", "old", "update_needed")])
        api.health_answer = {
            "overall_ok": False,
            "sections": [
                {
                    "id": "node_connection",
                    "title": "Connection",
                    "checks": [
                        {
                            "id": "node_version",
                            "label": "The node needs an update",
                            "ok": False,
                            "severity": "critical",
                            "fix_where": "node",
                            "docs_url": docs,
                            "help_label": "How to update a node",
                        }
                    ],
                }
            ],
        }
        _open_node(authed_page, "n-old")
        pane = _node_tab(authed_page, "health")
        link = pane.get_by_role("link", name="How to update a node")
        expect(link).to_have_attribute("href", docs)
        expect(link).to_have_attribute("target", "_blank")
        expect(authed_page.locator("#node-n-old .nd-status .pill:not(.nd-to-fix)").first).to_have_class("pill bad")

    def test_setup_health_uses_the_three_buckets(self, authed_page: Page, app_url: str) -> None:
        api = NodesApi(authed_page, _four_nodes())
        api.health_answer = {
            "overall_ok": False,
            "sections": [
                {
                    "id": "access",
                    "title": "Libraries",
                    "checks": [
                        {
                            "id": "lib_tv",
                            "label": "TV Shows isn't visible on this node",
                            "ok": False,
                            "severity": "critical",
                            "tooltip": "0 of 3 files found at the mapped path.",
                            "current": "/data/TV Shows → /media/tv",
                            "recommended": "/data/TV Shows → /media/TV Shows",
                            "fix_tab": "media",
                        },
                        {"id": "lib_movies", "label": "Movies visible, same files", "ok": True, "severity": "critical"},
                    ],
                },
                {
                    "id": "use",
                    "title": "Use",
                    "checks": [
                        {
                            "id": "no_group",
                            "label": "Not in any worker group yet",
                            "ok": False,
                            "severity": "recommended",
                            "reason": "Its 8 CPU cores sit idle until a group uses them.",
                            "help_url": "/settings#section-workers",
                            "help_label": "Open Workers",
                        },
                        {"id": "hidden", "label": "Internal detail", "ok": True, "severity": "info"},
                    ],
                },
            ],
        }
        authed_page.goto(f"{app_url}/nodes")
        expect(authed_page.locator("#node-n-nuc")).to_be_visible()
        _open_node(authed_page, "n-nuc")
        _node_tab(authed_page, "health")

        expect(authed_page.locator("#nodeHealthTitle")).to_have_text("nuc · Setup Health")
        expect(authed_page.locator("#nodeHealthSummary .pill")).to_have_text(["1 must fix", "1 recommended"])
        expect(authed_page.locator("#nodeHealthTabBadge")).to_have_text("1")
        must = authed_page.locator('.readiness-bucket[data-tier="critical"]')
        expect(must.locator("summary")).to_contain_text("Must fix")
        expect(must).to_contain_text("TV Shows isn't visible on this node")
        expect(must.locator(".readiness-current")).to_contain_text("/data/TV Shows → /media/tv")
        expect(must.locator(".readiness-recommended")).to_contain_text("/data/TV Shows → /media/TV Shows")
        recommended = authed_page.locator('.readiness-bucket[data-tier="recommended"]')
        expect(recommended).to_contain_text("Its 8 CPU cores sit idle")
        expect(recommended.locator("a", has_text="Open Workers")).to_have_attribute("href", "/settings#section-workers")
        good = authed_page.locator('.readiness-bucket[data-tier="ok"]')
        expect(good).to_contain_text("Movies visible, same files")
        expect(authed_page.locator("#nodeHealthBody")).not_to_contain_text("Internal detail")

        must.locator(".nd-health-fix").click()
        expect(authed_page.locator("#node-tab-media")).to_be_visible()

    @pytest.mark.parametrize("width", [390, 1440])
    def test_a_long_reason_shows_in_full_with_its_fix(self, authed_page: Page, app_url: str, width: int) -> None:
        """The reason was cut to one line, which hid the sentence that says what to do."""
        authed_page.set_viewport_size({"width": width, "height": 900})
        api = NodesApi(authed_page, _four_nodes())
        reason = (
            "The node can't write to Plex's database folder /config/Library/Application Support/Plex Media Server. "
            "Give the user the node runs as write access to that folder, then run this check again."
        )
        row = {"id": "w", "label": "Can write the database", "ok": False, "severity": "critical", "reason": reason}
        api.health_answer = {"overall_ok": False, "sections": [{"id": "db", "title": "Plex database", "checks": [row]}]}
        authed_page.goto(f"{app_url}/nodes")
        _open_node(authed_page, "n-tower")
        _node_tab(authed_page, "health")
        shown = authed_page.locator("#nodeHealthBody .rd-reason")
        expect(shown).to_have_text(reason)
        cut = shown.evaluate("el => el.scrollHeight > el.clientHeight + 1 || el.scrollWidth > el.clientWidth + 1")
        assert cut is False
        assert shown.evaluate("el => el.getBoundingClientRect().height") > 20  # Wrapped onto more than one line.

    def test_log_tab_shows_the_node_log(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, _four_nodes())
        _open_node(authed_page, "n-tower")
        _node_tab(authed_page, "log")
        expect(authed_page.locator("#nodeLog")).to_have_text("14:01:02 INFO node started\n14:01:03 INFO 1 GPU found")
        api.log_answer = {"lines": [_log("14:05:00", "later")]}
        authed_page.locator("#nodeLogRefresh").click()
        expect(authed_page.locator("#nodeLog")).to_have_text("14:05:00 INFO later")
        assert any("/log" in path for _, path, _ in api.calls)
        # The API's ISO times (already in this app's zone) read as the app's own log reads its times.
        api.log_answer = {"lines": [_log("2026-10-15T20:00:00+11:00", "zoned"), _log("2026-10-15T09:00:01Z", "utc")]}
        authed_page.locator("#nodeLogRefresh").click()
        expect(authed_page.locator("#nodeLog")).to_have_text(
            "2026-10-15 20:00:00 INFO zoned\n2026-10-15 09:00:01 INFO utc"
        )

    def test_settings_save_keeps_the_masked_key(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, _four_nodes())
        _open_node(authed_page, "n-tower")
        _node_tab(authed_page, "settings")
        expect(authed_page.locator("#nodeSetKey")).to_have_value("****")
        authed_page.locator("#nodeSetName").fill("tower-2")
        authed_page.locator("label[for='nodeSetEnabled']").click()
        authed_page.locator("#nodeSettingsSave").click()
        expect(authed_page.locator("#nodeSettingsResult")).to_have_text("Saved")
        assert api.bodies("PUT", "/nodes/n-tower") == [
            {
                "name": "tower-2",
                "url": "http://tower.lan:9494",
                "key": "****",
                "enabled": False,
                "edit_tag": "n-tower-1",
            }
        ]
        expect(authed_page.locator("#nodeModalName")).to_have_text("tower-2")
        expect(authed_page.locator("#node-n-tower .nd-name")).to_have_text("tower-2")

    def test_a_save_over_a_change_made_in_another_tab_is_refused_and_says_so(
        self, authed_page: Page, app_url: str
    ) -> None:
        page = authed_page
        page.clock.install()
        api = _open_nodes(page, app_url, _four_nodes())
        _open_node(page, "n-tower")
        _node_tab(page, "settings")
        # Another tab renames the node; this tab's next poll reads the new row while the dialog is still open.
        api._find("n-tower").update({"name": "tower-renamed", "edit_tag": "n-tower-2"})
        page.clock.run_for(10_500)
        expect(page.locator("#node-n-tower .nd-name")).to_have_text("tower-renamed")

        page.locator("label[for='nodeSetEnabled']").click()
        page.locator("#nodeSettingsSave").click()

        expect(page.locator("#nodeSettingsResult")).to_have_text(CHANGED_ELSEWHERE)
        assert [body["edit_tag"] for body in api.bodies("PUT", "/nodes/n-tower")] == ["n-tower-1"]
        assert (api._find("n-tower")["name"], api._find("n-tower")["enabled"]) == ("tower-renamed", True)

    def test_a_node_removed_in_another_tab_closes_its_dialog_on_the_next_poll(
        self, authed_page: Page, app_url: str
    ) -> None:
        """The dialog stayed open on a node that was gone, and its Save did nothing."""
        page = authed_page
        page.clock.install()
        api = _open_nodes(page, app_url, _four_nodes())
        _open_node(page, "n-tower")
        _node_tab(page, "settings")
        page.locator("#nodeSetName").fill("tower-2")  # unsaved edits can't be saved anywhere now
        api.nodes.remove(api._find("n-tower"))

        page.clock.run_for(10_500)

        expect(page.locator("#nodeModal")).to_be_hidden(timeout=5000)
        expect(page.locator("#toastBody")).to_have_text("tower was removed in another tab.")
        expect(page.locator("#node-n-tower")).to_have_count(0)

    @pytest.mark.parametrize("tab", ["settings", "media", "remove"])
    def test_a_save_after_the_node_was_removed_in_another_tab_closes_the_dialog_and_says_so(
        self, authed_page: Page, app_url: str, tab: str
    ) -> None:
        """Before this tab's next poll: the save answered "No node with id <hex>"."""
        page = authed_page
        nodes = _four_nodes()
        api = _open_nodes(page, app_url, nodes)
        _open_node(page, "n-tower")
        api.nodes.remove(api._find("n-tower"))

        if tab == "settings":
            _node_tab(page, "settings")
            page.locator("#nodeSetName").fill("tower-2")
            page.locator("#nodeSettingsSave").click()
        elif tab == "media":
            pane = _node_tab(page, "media")
            pane.locator(".nd-node").first.fill("/mnt/media/Movies")
            page.locator("#nodeSaveMappings").click()
        else:
            _node_tab(page, "settings")
            page.locator("#nodeRemove").click()
            accept_app_confirm(page)

        expect(page.locator("#nodeModal")).to_be_hidden(timeout=5000)
        expect(page.locator("#toastBody")).to_have_text("tower was removed in another tab.")
        expect(page.locator("#node-n-tower")).to_have_count(0)

    def test_a_settings_save_then_a_mappings_save_in_one_dialog_both_go_through(
        self, authed_page: Page, app_url: str
    ) -> None:
        page = authed_page
        api = _open_nodes(page, app_url, _four_nodes())
        _open_node(page, "n-tower")
        _node_tab(page, "settings")
        page.locator("#nodeSetName").fill("tower-2")
        page.locator("#nodeSettingsSave").click()
        expect(page.locator("#nodeSettingsResult")).to_have_text("Saved")

        pane = _node_tab(page, "media")
        pane.locator(".nd-node").first.fill("/mnt/media/Movies")
        page.locator("#nodeSaveMappings").click()

        expect(page.locator("#nodeMediaResult")).to_have_text("Saved")
        assert [body["edit_tag"] for body in api.bodies("PUT", "/nodes/n-tower")] == ["n-tower-1", "n-tower-2"]

    def test_a_slow_save_does_not_touch_the_next_nodes_dialog(self, authed_page: Page, app_url: str) -> None:
        page = authed_page
        api = _open_nodes(page, app_url, _four_nodes())
        held = Held(page, "POST", "/nodes/probe")
        _open_node(page, "n-tower")
        _node_tab(page, "settings")
        page.locator("#nodeSetKey").fill("new-key")
        page.locator("#nodeSettingsSave").click()
        route = held.wait(page)
        page.locator("#nodeModal .btn-close").first.click()
        page.locator("#nodeDiscardConfirm").click()
        expect(page.locator("#nodeModal")).to_be_hidden()
        _open_node(page, "n-nuc")
        _node_tab(page, "settings")
        page.locator("#nodeSetKey").fill("typed-for-nuc")

        with page.expect_response(lambda r: r.request.method == "PUT"):
            _fulfill_json(route, {"ok": True, "info": _probe_info()})

        assert api.bodies("PUT", "/nodes/n-tower")[0]["edit_tag"] == "n-tower-1"
        page.wait_for_timeout(300)
        expect(page.locator("#nodeSetKey")).to_have_value("typed-for-nuc")
        expect(page.locator("#nodeSettingsResult")).to_have_text("")
        expect(page.locator("#nodeSettingsSave")).to_be_enabled()

    def test_a_new_key_the_node_refuses_is_not_saved(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, _four_nodes())
        api.probe_answer = {"ok": False, "error": {"kind": "auth", "message": "The node refused this key."}}
        _open_node(authed_page, "n-tower")
        _node_tab(authed_page, "settings")
        authed_page.locator("#nodeSetKey").fill("wrong-key")
        authed_page.locator("#nodeSettingsSave").click()

        result = authed_page.locator("#nodeSettingsResult")
        expect(result).to_contain_text("Key refused.")
        expect(result).to_contain_text("Nothing was saved.")
        expect(result).to_have_class("sm-tres bad")
        expect(authed_page.locator("#nodeSetKey")).to_have_class(re.compile(r"\bis-invalid\b"))
        assert api.bodies("POST", "/nodes/probe") == [
            {"id": "n-tower", "url": "http://tower.lan:9494", "key": "wrong-key"}
        ]
        assert not api.bodies("PUT", "/nodes/n-tower")

    def test_a_new_key_the_node_accepts_is_saved(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, _four_nodes())
        _open_node(authed_page, "n-tower")
        _node_tab(authed_page, "settings")
        authed_page.locator("#nodeSetKey").fill("right-key")
        authed_page.locator("#nodeSettingsSave").click()
        expect(authed_page.locator("#nodeSettingsResult")).to_have_text("Saved")
        assert [b["key"] for b in api.bodies("PUT", "/nodes/n-tower")] == ["right-key"]

    def test_a_node_that_does_not_answer_still_saves_and_says_so(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, _four_nodes())
        api.probe_answer = {
            "ok": False,
            "error": {"kind": "unreachable", "message": "down", "reason": "refused"},
        }
        _open_node(authed_page, "n-tower")
        _node_tab(authed_page, "settings")
        authed_page.locator("#nodeSetUrl").fill("http://tower2.lan:9494")
        authed_page.locator("#nodeSetKey").fill("right-key")
        authed_page.locator("#nodeSettingsSave").click()
        result = authed_page.locator("#nodeSettingsResult")
        expect(result).to_contain_text("Saved. ")
        expect(result).to_have_class("sm-tres warn")
        assert len(api.bodies("PUT", "/nodes/n-tower")) == 1

    def test_send_work_switch_and_its_label_have_room(self, authed_page: Page, app_url: str) -> None:
        _open_nodes(authed_page, app_url, _four_nodes())
        _open_node(authed_page, "n-tower")
        _node_tab(authed_page, "settings")
        switch = authed_page.locator("#nodeSetEnabled").bounding_box()
        label = authed_page.locator("label[for='nodeSetEnabled']").bounding_box()
        assert label["x"] - (switch["x"] + switch["width"]) >= 6

    def test_a_plex_servers_database_node_cant_be_removed_and_says_where_to_pick_another(
        self, authed_page: Page, app_url: str
    ) -> None:
        reason = (
            'It opens Plex\'s database for Plex server "Home". '
            "First choose something else under Plex database on the server's Connection tab."
        )
        api = _open_nodes(authed_page, app_url, _four_nodes())

        _card_button(authed_page, "n-pc", "remove").click()

        expect(authed_page.locator("#toastTitle")).to_have_text("Couldn't remove gaming-pc")
        expect(authed_page.locator("#toastBody")).to_have_text(reason)
        _open_node(authed_page, "n-pc")
        authed_page.locator("#nodeRemove").click()
        expect(authed_page.locator("#nodeRemoveResult")).to_have_text(reason)
        expect(authed_page.locator("#appConfirmModal")).to_be_hidden()
        assert not [c for c in api.calls if c[0] == "DELETE"]

    def test_remove_refused_for_a_server_the_list_didnt_know_names_it(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, _four_nodes())
        api.delete_answer = (409, {"error": "in use", "used_by": [{"kind": "server", "id": "plex-1", "name": "Home"}]})
        _open_node(authed_page, "n-nuc")
        authed_page.locator("#nodeRemove").click()
        accept_app_confirm(authed_page)
        expect(authed_page.locator("#nodeRemoveResult")).to_have_text(
            'It opens Plex\'s database for Plex server "Home". '
            "First choose something else under Plex database on the server's Connection tab."
        )
        expect(authed_page.locator("#nodeModal")).to_be_visible()

    @pytest.mark.parametrize(
        ("groups", "question"),
        [
            ([], "This app stops using it. The node itself keeps running."),
            (
                [("GPUs", False), ("CPU Workers", False)],
                'This app stops using it and takes it out of worker groups "GPUs", "CPU Workers". '
                "The node itself keeps running.",
            ),
            (
                [("GPUs", False), ("Laptop", True)],
                'This app stops using it and takes it out of worker group "GPUs". Worker group "Laptop" has no other '
                "device, so it is removed too. The node itself keeps running.",
            ),
            (
                [("Laptop", True), ("Night", True)],
                'This app stops using it. Worker groups "Laptop", "Night" have no other device, so they are removed too. '
                "The node itself keeps running.",
            ),
        ],
        ids=["no-group", "stays-in-both", "one-emptied", "all-emptied"],
    )
    def test_the_bin_says_what_happens_then_removes_the_node(
        self, authed_page: Page, app_url: str, groups: list[tuple[str, bool]], question: str
    ) -> None:
        nodes = _four_nodes()
        used = [{"id": f"g{i}", "name": name, "only_node": only} for i, (name, only) in enumerate(groups)]
        nodes[3]["used_by"] = {"groups": used, "servers": []}
        api = _open_nodes(authed_page, app_url, nodes)

        _card_button(authed_page, "n-old", "remove").click()

        expect(authed_page.locator("#appConfirmModalTitleText")).to_have_text("Remove old-laptop?")
        expect(authed_page.locator("#appConfirmModalBody")).to_have_text(question)
        assert not [c for c in api.calls if c[0] == "DELETE"]
        accept_app_confirm(authed_page)
        expect(authed_page.locator("#node-n-old")).to_have_count(0)
        expect(authed_page.locator("#toastBody")).to_have_text("old-laptop was removed.")
        expect(authed_page.locator("#nodesAddBtn")).to_be_focused()
        assert [c[1] for c in api.calls if c[0] == "DELETE"] == ["/nodes/n-old"]

    def test_two_presses_of_the_bin_ask_once_and_never_answer_the_next_question(
        self, authed_page: Page, app_url: str
    ) -> None:
        """The second press waited unseen: a Remove of another node later removed the one that was kept, too."""
        page = authed_page
        api = _open_nodes(page, app_url, _four_nodes())
        page.evaluate("const b = document.querySelector('#node-n-old [data-act=remove]'); b.click(); b.click();")
        expect(page.locator("#appConfirmModalTitleText")).to_have_text("Remove old-laptop?")
        expect(page.locator("#appConfirmModalCancelBtn")).to_be_focused()
        page.keyboard.press("Enter")
        expect(page.locator("#appConfirmModal")).to_be_hidden()

        _card_button(page, "n-nuc", "remove").click()
        accept_app_confirm(page)

        expect(page.locator("#node-n-nuc")).to_have_count(0)
        expect(page.locator("#node-n-old")).to_be_visible()
        assert [c[1] for c in api.calls if c[0] == "DELETE"] == ["/nodes/n-nuc"]

    def test_a_removal_the_workers_didnt_follow_says_so(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, _four_nodes())
        api.delete_answer = (200, {"ok": True, "warning": "The live worker refresh failed."})
        _card_button(authed_page, "n-old", "remove").click()
        accept_app_confirm(authed_page)
        expect(authed_page.locator("#toastBody")).to_have_text(
            "old-laptop was removed. The live worker refresh failed."
        )

    def test_a_new_address_is_saved_with_the_key_the_app_has(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, _four_nodes())
        _open_node(authed_page, "n-old")
        authed_page.locator("#nodeSetUrl").fill("http://192.168.1.41:9494")
        authed_page.locator("#nodeSettingsSave").click()
        expect(authed_page.locator("#nodeSettingsResult")).to_have_text("Saved")
        asked = {"id": "n-old", "url": "http://192.168.1.41:9494", "key": "****"}
        assert api.bodies("POST", "/nodes/probe") == [asked]
        saved = api.bodies("PUT", "/nodes/n-old")
        assert [(body["url"], body["key"]) for body in saved] == [("http://192.168.1.41:9494", "****")]

    def test_remove_drops_the_row(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, _four_nodes())
        _open_node(authed_page, "n-old")
        _node_tab(authed_page, "settings")
        authed_page.locator("#nodeRemove").click()
        accept_app_confirm(authed_page)
        expect(authed_page.locator("#nodeModal")).to_be_hidden(timeout=5000)
        expect(authed_page.locator("#node-n-old")).to_have_count(0)
        assert [c[1] for c in api.calls if c[0] == "DELETE"] == ["/nodes/n-old"]
