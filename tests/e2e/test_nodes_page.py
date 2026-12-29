"""E2E: the Nodes page list, this app's own row and the Plex server's "Plex database" selector."""

from __future__ import annotations

import re

import pytest
from playwright.sync_api import Page, expect

from tests.e2e._nodes_page import (
    APP_VERSION,
    Held,
    NodesApi,
    _card_button,
    _four_nodes,
    _node,
    _node_tab,
    _open_node,
    _open_nodes,
)

from ._helpers import (
    _AUDIT_JS,
    DESKTOP,
    MORE,
    PHONE,
    _mock_server_page,
    _open_tab,
    _plex_ready_details,
    _plex_server,
    _save_and_read_put,
    _status,
    expect_modal_shown,
    open_add_node_by_address,
    watch_modal_shown,
)
from ._mocks import _fulfill_json


@pytest.mark.e2e
class TestSettingsSidebar:
    """The Nodes page is listed in Settings, so it keeps Settings' sidebar (and phone picker)."""

    def test_the_settings_sidebar_shows_with_nodes_current(self, authed_page: Page, app_url: str) -> None:
        _open_nodes(authed_page, app_url, _four_nodes())
        sidebar = authed_page.locator("#settings-sidebar")
        expect(sidebar).to_be_visible()
        expect(sidebar.locator("a.nav-link.active")).to_have_text("Nodes")
        expect(sidebar.locator('a[aria-current="page"]')).to_have_attribute("href", "/nodes")
        sidebar.get_by_role("link", name="Logging").click()
        expect(authed_page).to_have_url(re.compile(r"/settings#section-logging$"))

    def test_the_phone_picker_goes_back_to_a_settings_section(self, authed_page: Page, app_url: str) -> None:
        authed_page.set_viewport_size(PHONE)
        _open_nodes(authed_page, app_url, _four_nodes())
        picker = authed_page.locator("#settingsMobileSection")
        expect(picker).to_have_value("/nodes")
        expect(authed_page.locator("#settings-sidebar")).to_be_hidden()
        # Waits for the whole Settings page: until its scripts run, the picker shows its first entry.
        with authed_page.expect_navigation(url=re.compile(r"/settings#section-backups$")):
            picker.select_option(label="Backups")
        expect(authed_page.locator("#settingsMobileSection")).to_have_value("section-backups")


@pytest.mark.e2e
class TestNodeList:
    def test_every_card_has_edit_and_a_bin_and_a_problem_says_what_to_fix(
        self, authed_page: Page, app_url: str
    ) -> None:
        # Red is a node that gets no work (Setup Health's Must fix). The last value is the tab its Fix opens;
        # "update" is the Update button, which opens the update window instead.
        states = {
            "ready": ("✓ Ready", "ok", None),
            "update_needed": ("Update needed", "bad", "update"),
            "access_problem": ("Access problem", "bad", "media"),
            "gpu_lost": ("GPU lost", "warn", "health"),
            "offline": ("Offline", "bad", "health"),
            "key_refused": ("Key refused", "bad", "settings"),
            "no_ffmpeg": ("FFmpeg missing", "bad", "health"),
            "temp_problem": ("Temp folder problem", "bad", "health"),
            "duplicate": ("Added twice", "bad", "settings"),
            "connecting": ("Connecting…", "off", None),
            "disabled": ("Paused", "off", None),
        }
        nodes = [_node(f"n-{i}", f"node{i}", state, reason=f"why {i}") for i, state in enumerate(states)]
        _open_nodes(authed_page, app_url, nodes)

        for i, (chip, tone, fix_tab) in enumerate(states.values()):
            row = authed_page.locator(f"#node-n-{i}")
            pill = row.locator(".nd-status .pill")
            expect(pill).to_have_text(chip)
            expect(pill).to_have_class("pill" if tone == "off" else f"pill {tone}")
            expect(row.get_by_role("button", name=f"Edit node{i}")).to_have_text("Edit")
            expect(row.get_by_role("button", name=f"Remove node{i}")).to_be_visible()
            # The reason shows once: with its Fix when something is wrong, else beside the state.
            strip = row.locator(".nd-problem")
            if fix_tab:
                expect(strip).to_have_class(f"nd-problem {tone}")
                expect(strip).to_contain_text(f"why {i}")
                expect(row.locator(".nd-sub")).not_to_contain_text(f"why {i}")
                if fix_tab == "update":
                    expect(strip.get_by_role("button")).to_have_text("Update")
                    continue
                modal = _open_node(authed_page, f"n-{i}", "fix")
                expect(authed_page.locator(f"#node-tab-{fix_tab}")).to_be_visible()
                modal.locator(".btn-close").first.click()
                expect(modal).to_be_hidden()
            else:
                expect(strip).to_have_count(0)
                shown = 0 if chip == "Paused" else 1
                expect(row.locator(".nd-sub").get_by_text(f"why {i}")).to_have_count(shown)

    @pytest.mark.parametrize("state", ["ready", "offline"])
    def test_edit_opens_the_settings_whatever_the_nodes_state(
        self, authed_page: Page, app_url: str, state: str
    ) -> None:
        _open_nodes(authed_page, app_url, [_node("n-1", "box", state, reason="Nothing answered.")])
        _open_node(authed_page, "n-1")
        expect(authed_page.locator("#nodeSetUrl")).to_be_visible()
        expect(authed_page.locator("#nodeSetUrl")).to_have_value("http://box.lan:9494")

    def test_a_paused_node_says_so_once(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(
            authed_page,
            app_url,
            [_node("n-off", "spare", "disabled", enabled=False, reason="Paused. Resume it on the Nodes page.")],
        )
        api.health_answer = {
            "overall_ok": True,
            "sections": [
                {
                    "id": "node_connection",
                    "title": "Connection",
                    "checks": [
                        {
                            "id": "node_disabled",
                            "label": "Paused: no new work is sent",
                            "ok": False,
                            "severity": "info",
                            "informational": True,
                        }
                    ],
                }
            ],
        }
        card = authed_page.locator("#node-n-off")
        expect(card.locator(".nd-status .pill")).to_have_text("Paused")
        expect(card.locator(".nd-sub")).to_have_text(f"Takes no new files until you resume it. Version {APP_VERSION}.")
        expect(card).not_to_contain_text("Resume it on the Nodes page.")

        _open_node(authed_page, "n-off")
        _node_tab(authed_page, "overview")
        # One plain line that says how to undo it, not the chip's words twice.
        state = authed_page.locator("#nodeOverview .markers-kv > div").nth(1)
        expect(state).to_have_text("PausedNo new files go to it. To use it again, click Resume on its card.")
        pane = _node_tab(authed_page, "health")
        expect(pane.locator(".nd-note")).to_have_text("Paused: no new work is sent.")
        expect(pane.locator(".readiness-bucket")).to_have_count(0)

    def test_an_unused_plex_database_node_says_where_to_pick_it(self, authed_page: Page, app_url: str) -> None:
        _open_nodes(authed_page, app_url, [_node("n-db", "plex-box", roles=["plex_db"])])
        _open_node(authed_page, "n-db")
        _node_tab(authed_page, "overview")
        link = authed_page.locator("#nodeOverview").get_by_role(
            "link", name="Pick it on a Plex server's Connection tab"
        )
        expect(link).to_have_attribute("href", "/servers")

    def test_an_older_plex_helpers_log_tab_says_why_it_is_empty_without_an_error(
        self, authed_page: Page, app_url: str
    ) -> None:
        errors: list[str] = []
        authed_page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)
        message = "This Plex database node is an older release and can't share its log. Update it to see its log here."
        api = _open_nodes(authed_page, app_url, [_node("n-old", "helper", "update_needed", roles=["plex_db"])])
        api.log_answer = {"lines": [], "message": message}
        _open_node(authed_page, "n-old")
        _node_tab(authed_page, "log")
        expect(authed_page.locator("#nodeLog")).to_have_text(message)
        assert errors == []
        expect(authed_page.locator("#nodeHealthSummary")).to_have_text("")

    def test_a_ready_card_says_how_many_setup_health_rows_to_fix(self, authed_page: Page, app_url: str) -> None:
        nodes = [
            _node("n-gpu", "gpu-box", to_fix={"must_fix": 1, "recommended": 2}),
            _node("n-new", "new-box", to_fix={"must_fix": 0, "recommended": 1}),
            _node("n-ok", "ok-box", to_fix={"must_fix": 0, "recommended": 0}),
            _node("n-off", "off-box", "offline", to_fix={"must_fix": 1, "recommended": 0}),
        ]
        _open_nodes(authed_page, app_url, nodes)

        gpu = authed_page.locator("#node-n-gpu")
        expect(gpu.locator(".nd-to-fix")).to_have_text("1 must fix")
        expect(gpu.locator(".nd-to-fix")).to_have_class("pill bad nd-to-fix")
        new = authed_page.locator("#node-n-new")
        expect(new.locator(".nd-to-fix")).to_have_text("1 recommended")
        expect(new.locator(".nd-to-fix")).to_have_class("pill warn nd-to-fix")
        expect(authed_page.locator("#node-n-ok .nd-to-fix")).to_have_count(0)
        # The state chip already says what is wrong with a node that isn't ready.
        expect(authed_page.locator("#node-n-off .nd-to-fix")).to_have_count(0)

        _open_node(authed_page, "n-gpu", "health")
        expect(authed_page.locator("#node-tab-health")).to_be_visible()

    def test_a_card_has_a_column_per_gpu_and_cpu_with_a_line_per_worker(self, authed_page: Page, app_url: str) -> None:
        _open_nodes(authed_page, app_url, _four_nodes())

        tower = authed_page.locator("#node-n-tower")
        expect(tower.locator(".nd-sub")).to_have_text(f"Running 2 files. Version {APP_VERSION}.")
        gpu, cpu = tower.locator(".nd-dev").all()
        expect(gpu.locator("h3")).to_have_text("Quadro P50002 of 3 busy")
        lines = gpu.locator(".nd-run")
        expect(lines.locator(".nd-run-title")).to_have_text(
            ["Film 1, Previews", "Show S01E02, Intro & Credits", "Free"]
        )
        expect(lines.locator(".nd-run-pct")).to_have_text(["12%", "81%"])
        expect(lines.nth(1)).to_have_attribute("data-kind", "intro_credits")
        expect(lines.nth(1).locator(".nd-run-bar > span")).to_have_attribute("style", "width: 81%")
        # Nothing runs there: no lines, so an idle machine is a short card.
        expect(cpu.locator("h3")).to_have_text("CPU, 24 cores2 workers, idle")
        expect(cpu.locator("li")).to_have_count(0)

        pc = authed_page.locator("#node-n-pc")
        expect(pc.locator(".nd-sub")).to_have_text(
            f"Opens Plex's database for Home. Plex has it open · local disk. Version {APP_VERSION}."
        )
        expect(pc.locator(".nd-dev")).to_have_count(0)
        expect(pc.locator(".nd-ico i")).to_have_class("bi bi-windows")

    @pytest.mark.parametrize(
        ("system", "icon", "title"),
        [
            ("Darwin", "bi-apple", "macOS"),
            ("Windows", "bi-windows", "Windows"),
            ("Linux", "bi-pc-display-horizontal", None),
        ],
    )
    def test_the_icon_says_which_system_a_node_runs(
        self, authed_page: Page, app_url: str, system: str, icon: str, title: str | None
    ) -> None:
        _open_nodes(authed_page, app_url, [_node("n-1", "box", platform={"os": system})])
        tile = authed_page.locator("#node-n-1 .nd-ico")
        expect(tile.locator("i")).to_have_class(f"bi {icon}")
        assert tile.get_attribute("title") == title

    @pytest.mark.parametrize(
        ("node", "line"),
        [
            ({"used_by": {"groups": [{"id": "g", "name": "G"}]}}, "Nothing to do right now."),
            ({}, "Not in a worker group yet."),
            ({"roles": ["plex_db"]}, "Not used by a Plex server yet."),
            (
                {"roles": ["plex_db"], "state": "disabled", "enabled": False},
                "Not used by a Plex server yet. Not used until you resume it.",
            ),
            (
                {"state": "offline", "used_by": {"groups": [{"id": "g", "name": "G"}]}, "last_seen": None},
                "Worker node.",
            ),
        ],
        ids=["idle", "no-group", "plex-db-unused", "plex-db-paused", "offline"],
    )
    def test_the_line_under_the_name_says_what_the_node_is_doing(
        self, authed_page: Page, app_url: str, node: dict, line: str
    ) -> None:
        _open_nodes(authed_page, app_url, [_node("n-1", "box", **node)])
        expect(authed_page.locator("#node-n-1 .nd-sub")).to_have_text(f"{line} Version {APP_VERSION}.")

    def test_a_node_that_isnt_answering_shows_when_it_was_seen_not_its_old_hardware_or_idle(
        self, authed_page: Page, app_url: str
    ) -> None:
        """An offline card said "idle" beside the GPU and cores of its last answer, as if it were up and waiting."""
        _open_nodes(authed_page, app_url, _four_nodes())

        old = authed_page.locator("#node-n-old")
        expect(old.locator(".nd-sub")).to_have_text(
            f"Not in a worker group yet. Last answered 10 min ago. Version {APP_VERSION}."
        )
        expect(old.locator(".nd-dev")).to_have_count(0)
        # It answers, but gets no work until its folder is back.
        expect(authed_page.locator("#node-n-nuc .nd-dev")).to_have_count(0)

        _open_node(authed_page, "n-old")
        overview = authed_page.locator("#nodeOverview")
        expect(overview).to_contain_text("Last answered10 min ago")
        expect(overview).not_to_contain_text("idle")
        expect(overview).not_to_contain_text("load")
        expect(overview).not_to_contain_text("free of")

    @pytest.mark.parametrize("count", [0, 4], ids=["no-nodes", "four-nodes"])
    def test_the_header_links_the_guide_whatever_the_list_holds(
        self, authed_page: Page, app_url: str, count: int
    ) -> None:
        _open_nodes(authed_page, app_url, _four_nodes()[:count])
        guide = authed_page.locator(".page-header").get_by_role("link", name="Nodes guide")
        expect(guide).to_have_attribute("href", "https://mediapreviewgenerator.dev/remote-nodes/")
        expect(guide).to_have_attribute("target", "_blank")

    def test_empty_list_explains_nodes_and_links_the_docs(self, authed_page: Page, app_url: str) -> None:
        _open_nodes(authed_page, app_url, [])
        empty = authed_page.locator(".nd-empty")
        expect(empty).to_contain_text("No nodes yet")
        expect(empty).to_contain_text("lend its GPU or CPU")
        expect(empty.locator("a")).to_have_attribute("href", "https://mediapreviewgenerator.dev/remote-nodes/")
        # Nothing to check yet: the button is hidden, not greyed out.
        expect(authed_page.locator("#nodesCheckNow")).to_be_hidden()
        watch_modal_shown(authed_page, "addNodeModal")
        empty.locator(".nd-add").click()
        expect_modal_shown(authed_page, "addNodeModal")

    def test_check_now_checks_every_node_in_one_request_and_says_checking_until_done(
        self, authed_page: Page, app_url: str
    ) -> None:
        api = _open_nodes(authed_page, app_url, _four_nodes())
        api.check_reads = 2
        api.after_check = {"n-old": {"state": "ready", "reason": ""}}
        button = authed_page.locator("#nodesCheckNow")

        button.click()

        expect(button).to_have_text("Checking…")
        expect(button).to_be_disabled()
        expect(authed_page.locator("#node-n-old .nd-status .pill")).not_to_have_text("✓ Ready")
        expect(button).to_have_text("Check again", timeout=10000)
        expect(button).to_be_enabled()
        expect(authed_page.locator("#node-n-old .nd-status .pill")).to_have_text("✓ Ready")
        assert [path for method, path, _ in api.calls if method == "POST"] == ["/nodes/check"]

    def test_check_now_that_fails_says_why(self, authed_page: Page, app_url: str) -> None:
        _open_nodes(authed_page, app_url, _four_nodes())
        authed_page.route("**/api/nodes/check", lambda r: _fulfill_json(r, {"error": "Busy"}, 500))

        authed_page.locator("#nodesCheckNow").click()

        expect(authed_page.locator("#toastTitle")).to_have_text("Couldn't check the nodes")
        expect(authed_page.locator("#toastBody")).to_contain_text("Busy")

    def test_check_now_gives_focus_back_to_its_button_when_done(self, authed_page: Page, app_url: str) -> None:
        """Disabled while checking, the button dropped the focus to the page and never took it back."""
        api = _open_nodes(authed_page, app_url, _four_nodes())
        api.check_reads = 1
        button = authed_page.locator("#nodesCheckNow")
        button.focus()

        authed_page.keyboard.press("Enter")

        expect(button).to_have_text("Checking…")
        expect(button).to_have_text("Check again", timeout=10000)
        expect(button).to_be_focused()

    def test_check_now_says_how_often_nodes_are_checked_without_it(self, authed_page: Page, app_url: str) -> None:
        _open_nodes(authed_page, app_url, _four_nodes())
        button = authed_page.locator("#nodesCheckNow")
        button.hover()
        tip = authed_page.locator(".tooltip.show")
        expect(tip).to_contain_text("checked every 30 seconds")
        expect(tip).to_contain_text("Checks every node now")

    def test_an_offline_card_can_be_checked_at_once(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, _four_nodes())
        api.check_reads = 2
        api.after_check = {"n-old": {"state": "ready", "reason": ""}}
        check = _card_button(authed_page, "n-old", "check")
        expect(check).to_have_text("Check again")
        check.focus()

        authed_page.keyboard.press("Enter")

        expect(check).to_have_text("Checking…")
        # The card was redrawn meanwhile; a second press sends nothing.
        expect(check).to_be_focused()
        authed_page.keyboard.press("Enter")
        expect(authed_page.locator("#node-n-old .nd-status .pill")).to_have_text("✓ Ready", timeout=10000)
        expect(authed_page.locator("#node-n-old .nd-problem")).to_have_count(0)
        expect(_card_button(authed_page, "n-old", "edit")).to_be_focused()
        assert [path for method, path, _ in api.calls if method == "POST"] == ["/nodes/n-old/check"]

    def test_a_check_of_one_node_that_fails_says_why(self, authed_page: Page, app_url: str) -> None:
        _open_nodes(authed_page, app_url, _four_nodes())
        authed_page.route("**/api/nodes/n-old/check", lambda r: _fulfill_json(r, {"error": "Busy"}, 500))
        _card_button(authed_page, "n-old", "check").click()
        expect(authed_page.locator("#toastTitle")).to_have_text("Couldn't check old-laptop")
        expect(authed_page.locator("#toastBody")).to_contain_text("Busy")

    def test_only_an_offline_node_this_app_calls_has_check_again(self, authed_page: Page, app_url: str) -> None:
        # A node that calls the app is noticed when it calls: asking does nothing.
        nodes = [_node("n-link", "link-box", "offline", connects="node", url=""), *_four_nodes()]
        _open_nodes(authed_page, app_url, nodes)
        expect(authed_page.locator('#nodeList [data-act="check"]')).to_have_count(1)
        expect(_card_button(authed_page, "n-old", "check")).to_be_visible()

    def test_a_poll_under_way_does_not_undo_a_save(self, authed_page: Page, app_url: str) -> None:
        page = authed_page
        api = _open_nodes(page, app_url, _four_nodes())
        _open_node(page, "n-tower")
        held = Held(page, "GET", "/api/nodes")
        page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        route = held.wait(page)
        old = {"nodes": [dict(n) for n in api.nodes], "app_version": APP_VERSION, "this_app": api.this_app}
        _node_tab(page, "settings")
        page.locator("#nodeSetName").fill("renamed")
        with page.expect_response(lambda r: r.request.method == "PUT"):
            page.locator("#nodeSettingsSave").click()
        expect(page.locator("#node-n-tower .nd-name")).to_have_text("renamed")

        _fulfill_json(route, old)

        page.wait_for_timeout(400)
        expect(page.locator("#node-n-tower .nd-name")).to_have_text("renamed", timeout=100)

    def test_list_is_polled(self, authed_page: Page, app_url: str) -> None:
        authed_page.clock.install()
        nodes = _four_nodes()
        _open_nodes(authed_page, app_url, nodes)
        nodes[3]["state"] = "ready"
        nodes[3]["reason"] = ""
        authed_page.clock.run_for(10_500)
        expect(authed_page.locator("#node-n-old .nd-status .pill")).to_have_text("✓ Ready")

    def test_the_url_hash_opens_that_node(self, authed_page: Page, app_url: str) -> None:
        _open_nodes(authed_page, app_url, _four_nodes(), path="/nodes#node-n-nuc")
        expect(authed_page.locator("#nodeModal")).to_be_visible()
        expect(authed_page.locator("#nodeModalName")).to_have_text("nuc")
        expect(authed_page.locator("#nodeModalState")).to_have_text("Access problem")

    def test_a_hash_with_a_tab_opens_that_tab(self, authed_page: Page, app_url: str) -> None:
        # The bell's "Fix key" links here.
        _open_nodes(authed_page, app_url, _four_nodes(), path="/nodes#node-n-tower/settings")
        expect(authed_page.locator("#node-tab-settings")).to_be_visible()
        expect(authed_page.locator("#nodeModalName")).to_have_text("tower")

    def test_the_bells_test_access_link_opens_media_and_runs_the_test(self, authed_page: Page, app_url: str) -> None:
        api = NodesApi(authed_page, _four_nodes())
        with authed_page.expect_response(lambda r: r.url.endswith("/test-access")):
            authed_page.goto(f"{app_url}/nodes#node-n-nuc/media/test")
        expect(authed_page.locator("#node-tab-media")).to_be_visible()
        assert [path for method, path, _ in api.calls if method == "POST"] == ["/nodes/n-nuc/test-access"]

    def test_an_open_node_is_in_the_page_address(self, authed_page: Page, app_url: str) -> None:
        _open_nodes(authed_page, app_url, _four_nodes())
        _open_node(authed_page, "n-nuc", "fix")
        expect(authed_page.locator("#node-tab-media")).to_be_visible()
        assert authed_page.evaluate("() => window.location.hash") == "#node-n-nuc"

    def test_settings_menu_opens_the_page(self, authed_page: Page, app_url: str) -> None:
        NodesApi(authed_page, [])
        authed_page.goto(f"{app_url}/")
        authed_page.locator("#navSettingsDropdown").hover()
        authed_page.locator("#navSettingsMenu .dropdown-item", has_text="Nodes").click()
        authed_page.wait_for_url(f"{app_url}/nodes")
        expect(authed_page.locator("#navSettingsDropdown")).to_have_class("nav-link dropdown-toggle active")
        expect(authed_page.locator('#navSettingsMenu .dropdown-item[href="/nodes"]')).to_have_attribute(
            "aria-current", "page"
        )

    def test_phone_width_fits(self, authed_page: Page, app_url: str) -> None:
        authed_page.set_viewport_size(PHONE)
        _open_nodes(authed_page, app_url, _four_nodes())
        assert authed_page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        _open_node(authed_page, "n-tower")
        assert authed_page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        _node_tab(authed_page, "media")
        expect(authed_page.locator("#nodeMediaEditor .nd-app")).to_be_visible()

    def test_on_a_phone_every_tab_shows_and_each_path_field_is_labelled(self, authed_page: Page, app_url: str) -> None:
        authed_page.set_viewport_size(PHONE)
        _open_nodes(authed_page, app_url, _four_nodes())
        _open_node(authed_page, "n-tower")
        width = authed_page.viewport_size["width"]
        for tab in ("overview", "media", "health", "log", "settings"):
            box = authed_page.locator(f'#nodeModal .sm-rail [data-tab="{tab}"]').bounding_box()
            assert box["x"] >= 0 and box["x"] + box["width"] <= width, tab
        _node_tab(authed_page, "media")
        row = authed_page.locator("#nodeMediaEditor .nd-map-row").first
        expect(row.locator(".nd-mini-app")).to_have_text("Path on this app")
        expect(row.locator(".nd-mini-app")).to_be_visible()
        expect(row.locator(".nd-mini-node")).to_have_text("Path on the node")
        expect(row.locator(".nd-mini-node")).to_be_visible()
        # On a wide screen the column headers say it once instead.
        authed_page.set_viewport_size(DESKTOP)
        expect(row.locator(".nd-mini-app")).to_be_hidden()

    def test_info_icons_follow_the_app_rule(self, authed_page: Page, app_url: str) -> None:
        nodes = _four_nodes()
        _open_nodes(authed_page, app_url, nodes)
        open_add_node_by_address(authed_page)
        icons = authed_page.evaluate(_AUDIT_JS)
        assert len(icons) >= 8
        for icon in icons:
            assert icon["hint"], icon
            if icon["hasDetail"]:
                assert icon["hint"].endswith(f" {MORE}") and icon["pointerClass"], icon
            else:
                assert "click for" not in icon["hint"].lower() and not icon["pointerClass"], icon


@pytest.mark.e2e
class TestThisAppRow:
    """This app's own machine is listed first, like a node, but it isn't one: nothing to open, edit or remove."""

    def test_it_comes_first_with_the_main_badge_hardware_and_who_uses_it(self, authed_page: Page, app_url: str) -> None:
        _open_nodes(authed_page, app_url, _four_nodes())
        row = authed_page.locator(".nd-row").first
        expect(row).to_have_class(re.compile(r"\bnd-this-app\b"))
        expect(row.locator(".nd-name")).to_contain_text("This app")
        badge = row.locator(".nd-main")
        expect(badge).to_have_text("Main")
        assert "can't be edited or removed here" in (
            badge.get_attribute("data-bs-original-title") or badge.get_attribute("title") or ""
        )
        badge.focus()
        expect(authed_page.locator(".tooltip")).to_contain_text("keeps the queue and settings")
        expect(row.locator(".nd-sub")).to_have_text(f"Nothing to do right now. Version {APP_VERSION}.")
        expect(row.locator(".nd-dev h3")).to_have_text(["RTX 40902 workers, idle", "CPU, 16 cores1 worker, idle"])
        expect(row.locator(".nd-status .pill")).to_have_text("✓ Running")
        expect(row.locator(".nd-status .pill")).to_have_class("pill ok")

    def test_an_lspci_gpu_name_shows_its_model_and_keeps_the_full_name_as_a_tip(
        self, authed_page: Page, app_url: str
    ) -> None:
        # Linux names Intel/AMD GPUs the lspci way; the whole name ran over the status column on a production server.
        full = "Intel Corporation Raptor Lake-S GT1 [UHD Graphics 770] (rev 04)"
        api = NodesApi(authed_page, _four_nodes())
        api.this_app["gpus"] = [{"device": "/dev/dri/renderD128", "name": full, "type": "INTEL", "status": "ok"}]
        authed_page.goto(f"{app_url}/nodes")
        name = authed_page.locator(".nd-this-app .nd-dev-name").first
        expect(name).to_have_text("UHD Graphics 770")
        expect(name).to_have_attribute("title", full)

    def test_a_gpu_that_doesnt_work_or_has_no_workers_says_so(self, authed_page: Page, app_url: str) -> None:
        api = NodesApi(authed_page, [])
        api.this_app["gpus"].append(
            {"device": "cuda:1", "name": "RTX 3060", "type": "NVIDIA", "status": "failed", "error": "No driver"}
        )
        api.this_app["workers"] = [{"device": "cuda:0", "count": 2}]
        authed_page.goto(f"{app_url}/nodes")
        use = authed_page.locator(".nd-this-app .nd-dev-use")
        expect(use).to_have_text(["2 workers, idle", "Not working", "No workers"])
        expect(use.nth(1)).to_have_attribute("title", "No driver")

    def test_it_has_a_workers_link_and_no_node_actions(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, _four_nodes())
        row = authed_page.locator(".nd-this-app")
        expect(row.locator("button")).to_have_count(0)
        for name in ("Check again", "Edit", "Remove", "Open", "Fix", "Setup Health"):
            expect(row.get_by_text(name, exact=True)).to_have_count(0)
        assert row.get_attribute("id") is None and row.get_attribute("data-id") is None
        link = row.get_by_role("link", name="Change workers")
        expect(link).to_have_attribute("href", "/settings#section-workers")
        # Its row isn't a node: the page asked /api/nodes for the list and nothing else.
        assert {(method, path) for method, path, _ in api.calls} == {("GET", "/nodes")}
        link.click()
        expect(authed_page).to_have_url(re.compile(r"/settings#section-workers$"))

    def test_with_no_nodes_the_explanation_still_shows_below_it(self, authed_page: Page, app_url: str) -> None:
        _open_nodes(authed_page, app_url, [])
        row = authed_page.locator(".nd-this-app")
        empty = authed_page.locator("#nodeList .nd-empty")
        expect(row).to_be_visible()
        expect(empty).to_contain_text("No nodes yet")
        assert empty.bounding_box()["y"] > row.bounding_box()["y"] + row.bounding_box()["height"]
        expect(authed_page.locator("#nodeList .nd-row")).to_have_count(0)
        expect(authed_page.locator("#nodesCheckNow")).to_be_hidden()

    def test_node_rows_below_it_still_open(self, authed_page: Page, app_url: str) -> None:
        _open_nodes(authed_page, app_url, _four_nodes())
        expect(authed_page.locator("#nodeList .nd-row")).to_have_count(4)
        expect(authed_page.locator("#nodesCheckNow")).to_be_visible()
        modal = _open_node(authed_page, "n-tower")
        expect(modal.locator("#nodeModalName")).to_have_text("tower")

    @pytest.mark.parametrize("size", [DESKTOP, PHONE], ids=["desktop", "phone"])
    def test_every_cards_buttons_line_up_and_are_easy_to_hit(self, authed_page: Page, app_url: str, size: dict) -> None:
        authed_page.set_viewport_size(size)
        _open_nodes(authed_page, app_url, _four_nodes())
        assert authed_page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        rights = set()
        for row in authed_page.locator(".nd-row").all():
            name, buttons = row.locator(".nd-name").bounding_box(), row.locator(".nd-acts").bounding_box()
            rights.add(round(buttons["x"] + buttons["width"]))
            if size == PHONE:
                # Under the name, where three buttons with their words fit.
                assert buttons["y"] >= name["y"] + name["height"]
                boxes = [b.bounding_box() for b in row.locator(".nd-acts .btn, .nd-acts .ibtn, .nd-problem .btn").all()]
                assert all(box["height"] >= 44 for box in boxes)
            else:
                assert name["y"] < buttons["y"] + buttons["height"] and buttons["y"] < name["y"] + name["height"]
                assert buttons["x"] >= name["x"] + name["width"]
        assert len(rights) == 1


@pytest.mark.e2e
class TestPlexDatabaseSelector:
    def _open(
        self, page: Page, app_url: str, agent: dict | None, details: dict | None = None, nodes: list | None = None
    ) -> dict:
        server = _plex_server()
        if agent is not None:
            server["markers"]["plex"]["agent"] = agent
        captured = _mock_server_page(page, server, _status(server, "ready", "", details or _plex_ready_details()))
        NodesApi(page, nodes or _four_nodes())
        _open_tab(page, app_url, server, tab="general")
        # The node list has answered once the gaming-pc entry is there.
        expect(page.locator("#markersPlexDatabase option[value='n-pc']")).to_be_attached(timeout=5000)
        return captured

    def test_lists_only_plex_database_nodes(self, authed_page: Page, app_url: str) -> None:
        self._open(authed_page, app_url, None)
        # tower, nuc and old-laptop are worker-only nodes: not a route to Plex's database.
        expect(authed_page.locator("#markersPlexDatabase option")).to_have_text(
            ["Open it from this app", "Through a Plex database node: gaming-pc"]
        )
        expect(authed_page.locator("#markersPlexDatabase")).to_have_value("")
        expect(authed_page.locator("#markersAgentState")).to_be_hidden()

    def test_choosing_a_node_saves_enabled_and_node_id(self, authed_page: Page, app_url: str) -> None:
        self._open(authed_page, app_url, None)
        authed_page.locator("#markersPlexDatabase").select_option("n-pc")
        expect(authed_page.locator("#markersAgentState")).to_contain_text("Save to use gaming-pc")
        body = _save_and_read_put(authed_page, "plex-1")
        assert body["markers"]["plex"]["agent"] == {"enabled": True, "node_id": "n-pc"}

    def test_opening_from_this_app_saves_it_off(self, authed_page: Page, app_url: str) -> None:
        self._open(authed_page, app_url, {"enabled": True, "node_id": "n-pc"})
        authed_page.locator("#markersPlexDatabase").select_option("")
        expect(authed_page.locator("#markersAgentState")).to_be_hidden()
        body = _save_and_read_put(authed_page, "plex-1")
        assert body["markers"]["plex"]["agent"] == {"enabled": False, "node_id": None}

    def test_untouched_server_without_a_route_posts_no_agent(self, authed_page: Page, app_url: str) -> None:
        self._open(authed_page, app_url, None)
        body = _save_and_read_put(authed_page, "plex-1")
        assert "agent" not in body["markers"]["plex"]

    def test_status_line_names_the_node_and_its_version(self, authed_page: Page, app_url: str) -> None:
        details = {**_plex_ready_details(), "agent": {"state": "connected", "version": APP_VERSION, "url": "x"}}
        self._open(authed_page, app_url, {"enabled": True, "node_id": "n-pc"}, details)
        expect(authed_page.locator("#markersPlexDatabase")).to_have_value("n-pc")
        state = authed_page.locator("#markersAgentState")
        expect(state).to_contain_text("Connected")
        expect(state).to_contain_text(f"gaming-pc · v{APP_VERSION}")
        expect(state.locator("#markersAgentCheckBtn")).to_be_visible()

    @pytest.mark.parametrize(
        ("agent_state", "badge"),
        [("unreachable", "Can't reach it"), ("rejected", "Key refused"), ("incompatible", "Update needed")],
    )
    def test_status_line_keeps_the_problem_badges(
        self, authed_page: Page, app_url: str, agent_state: str, badge: str
    ) -> None:
        details = {**_plex_ready_details(), "agent": {"state": agent_state}}
        self._open(authed_page, app_url, {"enabled": True, "node_id": "n-pc"}, details)
        expect(authed_page.locator("#markersAgentState")).to_contain_text(badge)

    def test_a_node_no_longer_listed_stays_selected(self, authed_page: Page, app_url: str) -> None:
        self._open(authed_page, app_url, {"enabled": True, "node_id": "n-gone"})
        select = authed_page.locator("#markersPlexDatabase")
        expect(select).to_have_value("n-gone")
        expect(select.locator("option[value='n-gone']")).to_contain_text("not on the Nodes page")
        body = _save_and_read_put(authed_page, "plex-1")
        assert "agent" not in body["markers"]["plex"], "the app keeps what a save leaves out"

    def test_a_saved_node_that_hasnt_answered_yet_keeps_its_name(self, authed_page: Page, app_url: str) -> None:
        # After a restart a node reports no roles until its first check answers.
        waking = _node("n-wake", "plex-box", "connecting", roles=[], gpus=[], cpu={})
        self._open(authed_page, app_url, {"enabled": True, "node_id": "n-wake"}, nodes=[*_four_nodes(), waking])
        select = authed_page.locator("#markersPlexDatabase")
        expect(select).to_have_value("n-wake")
        expect(select.locator("option[value='n-wake']")).to_have_text("Through a Plex database node: plex-box")

    def test_a_node_turned_off_is_offered_and_a_server_left_on_this_app_remembers_it(
        self, authed_page: Page, app_url: str
    ) -> None:
        # The upgrade turns a switched-off Plex helper into a node turned off, which never answers with its roles; its
        # server opens the database itself and remembers the node for when it is switched back.
        off = _node("n-off", "plex-helper", "disabled", enabled=False, roles=[], gpus=[], cpu={})
        self._open(authed_page, app_url, {"enabled": False, "node_id": "n-off"}, nodes=[*_four_nodes(), off])
        select = authed_page.locator("#markersPlexDatabase")
        expect(select.locator("option[value='n-off']")).to_have_text(
            "Through a Plex database node: plex-helper · paused"
        )
        expect(select).to_have_value("")
        body = _save_and_read_put(authed_page, "plex-1")
        assert "agent" not in body["markers"]["plex"], "the app keeps what a save leaves out"

    @pytest.mark.parametrize("agent", [None, {"enabled": True, "node_id": "n-pc"}], ids=["this-app", "node"])
    def test_add_a_node_opens_the_nodes_page_and_keeps_the_choice(
        self, authed_page: Page, app_url: str, agent: dict | None
    ) -> None:
        self._open(authed_page, app_url, agent)
        chosen = "n-pc" if agent else ""
        with authed_page.context.expect_page() as opened:
            authed_page.locator("#markersAddPlexDbNode").click()
        new_page = opened.value
        new_page.wait_for_load_state("domcontentloaded")
        assert new_page.url.endswith("/nodes#add-plex-db-plex-1")
        new_page.close()
        expect(authed_page.locator("#markersPlexDatabase")).to_have_value(chosen)

    def _come_back(self, page: Page) -> None:
        # The browser under test keeps every tab focused, so coming back to this one is said out loud.
        page.evaluate("window.dispatchEvent(new Event('focus'))")

    def test_a_node_chosen_from_the_link_shows_on_the_way_back_and_a_save_keeps_it(
        self, authed_page: Page, app_url: str
    ) -> None:
        """The dialog left open kept its old choice, so its next Save switched the new node off again."""
        page = authed_page
        server = _plex_server()
        _mock_server_page(page, server, _status(server, "ready", "", _plex_ready_details()))
        NodesApi(page, _four_nodes())
        _open_tab(page, app_url, server, tab="general")
        select = page.locator("#markersPlexDatabase")
        expect(select.locator("option[value='n-pc']")).to_be_attached(timeout=5000)
        with page.context.expect_page() as opened:
            page.locator("#markersAddPlexDbNode").click()
        opened.value.close()
        server["markers"]["plex"]["agent"] = {"enabled": True, "node_id": "n-pc"}

        self._come_back(page)

        expect(select).to_have_value("n-pc")
        expect(page.locator("#editServerSave")).to_be_disabled()
        body = _save_and_read_put(page, "plex-1")
        assert "agent" not in body["markers"]["plex"]

    def test_a_choice_changed_here_stays_on_the_way_back(self, authed_page: Page, app_url: str) -> None:
        self._open(authed_page, app_url, {"enabled": True, "node_id": "n-pc"})
        with authed_page.context.expect_page() as opened:
            authed_page.locator("#markersAddPlexDbNode").click()
        opened.value.close()
        authed_page.locator("#markersPlexDatabase").select_option("")

        with authed_page.expect_response(re.compile(r"/api/nodes$")):
            self._come_back(authed_page)

        expect(authed_page.locator("#markersPlexDatabase")).to_have_value("")
        body = _save_and_read_put(authed_page, "plex-1")
        assert body["markers"]["plex"]["agent"] == {"enabled": False, "node_id": None}

    def test_add_a_node_is_not_an_edit_of_the_server(self, authed_page: Page, app_url: str) -> None:
        """The select's input event reached the dialog: Save turned on and closing asked to discard nothing."""
        self._open(authed_page, app_url, None)
        expect(authed_page.locator("#editServerSave")).to_be_disabled()
        with authed_page.context.expect_page() as opened:
            authed_page.locator("#markersAddPlexDbNode").click()
        opened.value.close()

        expect(authed_page.locator("#markersPlexDatabase")).to_have_value("")
        expect(authed_page.locator("#editServerDirty")).to_be_hidden()
        expect(authed_page.locator("#editServerSave")).to_be_disabled()

    @pytest.mark.parametrize("key", ["End", "ArrowDown"])
    def test_arrowing_through_the_choices_never_opens_the_nodes_page(
        self, authed_page: Page, app_url: str, key: str
    ) -> None:
        """Lab: "Add a Plex database node…" was the list's last entry, so End, or the arrow keys past the last node,
        opened the Nodes page in a new tab on every key press that reached it."""
        self._open(authed_page, app_url, None)
        select = authed_page.locator("#markersPlexDatabase")
        select.focus()
        opened: list[Page] = []
        authed_page.context.on("page", lambda tab: opened.append(tab))
        for _ in range(3):
            authed_page.keyboard.press(key)
        expect(select).to_have_value("n-pc")
        # A tab opened by a key press is announced before the next round trip to the page answers.
        authed_page.evaluate("1")
        assert not opened, [p.url for p in opened]

    def test_setup_health_link_lands_on_the_selector(self, authed_page: Page, app_url: str) -> None:
        server = _plex_server()
        _mock_server_page(authed_page, server, _status(server, "ready", "", _plex_ready_details()))
        NodesApi(authed_page, _four_nodes())
        check = {
            "id": "chapters_helper",
            "label": "Chapter thumbnails need Plex's database",
            "ok": False,
            "severity": "recommended",
            "reason": "Plex runs on another machine.",
            "actions": {},
            "note": {"text": "Pick a Plex database node on the Connection tab.", "configure_plex_helper": True},
        }
        section = {"id": "chapters", "title": "Chapters", "checks": [check]}
        envelope = {"vendor": "plex", "overall_ok": False, "sections": [section]}
        authed_page.route("**/api/servers/*/previews-readiness", lambda route: _fulfill_json(route, envelope))
        _open_tab(authed_page, app_url, server, tab="health")

        authed_page.locator(".chapter-helper-link").click()

        expect(authed_page.locator("#edit-tab-general")).to_be_visible()
        expect(authed_page.locator("#markersPlexDatabase")).to_be_in_viewport()


def _files(*percents: float) -> list[dict]:
    return [{"title": f"Film {i}", "kind": "previews", "percent": p, "device": None} for i, p in enumerate(percents, 1)]


@pytest.mark.e2e
class TestPauseAndRunningFiles:
    def test_a_device_with_many_workers_shows_eight_files_and_counts_the_rest(
        self, authed_page: Page, app_url: str
    ) -> None:
        files = _files(*range(1, 12))
        node = _node("n-1", "box", workers=[{"device": None, "count": 20}], running=files)
        api = _open_nodes(authed_page, app_url, [node])

        cpu = authed_page.locator("#node-n-1 .nd-dev")
        expect(cpu.locator(".nd-dev-use")).to_have_text("11 of 20 busy")
        expect(cpu.locator(".nd-run")).to_have_count(8)
        expect(cpu.locator("li").last).to_have_text("and 3 more")

        # With fewer files the free workers fill it up to eight lines, not to twenty.
        api.nodes[0]["running"] = files[:5]
        authed_page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        expect(cpu.locator(".nd-run.free")).to_have_count(3)
        expect(cpu.locator("li")).to_have_count(8)

    def test_a_file_its_gpu_couldnt_do_says_the_cpu_does_it(self, authed_page: Page, app_url: str) -> None:
        file = {"title": "Film 1", "kind": "previews", "percent": 5, "device": "cuda:0", "on_cpu": True}
        gpu = {"type": "NVIDIA", "device": "cuda:0", "name": "GTX 1650", "status": "ok"}
        _open_nodes(authed_page, app_url, [_node("n-1", "box", gpus=[gpu], running=[file, {**file, "on_cpu": False}])])
        expect(authed_page.locator("#node-n-1 .nd-run-pct")).to_have_text(["on CPU, 5%", "5%"])

    def test_a_file_on_a_gpu_that_left_the_machine_still_shows(self, authed_page: Page, app_url: str) -> None:
        file = {"title": "Film 1", "kind": "previews", "percent": 5, "device": "cuda:7"}
        _open_nodes(authed_page, app_url, [_node("n-1", "box", running=[file])])
        columns = authed_page.locator("#node-n-1 .nd-dev h3")
        expect(columns).to_have_text(["CPU, 8 coresNo workers", "cuda:71 of 1 busy"])

    def test_this_apps_files_move_without_replacing_its_card(self, authed_page: Page, app_url: str) -> None:
        authed_page.clock.install()
        api = NodesApi(authed_page, [_node("n-1", "box")])
        api.this_app["running"] = _files(10)
        authed_page.goto(f"{app_url}/nodes")

        card = authed_page.locator(".nd-this-app")
        expect(card.locator(".nd-work")).to_have_text("Running 1 file.")

        # Its files alone make the page read sooner, and new files leave the card's link in place.
        link = card.locator(".nd-workers")
        link.evaluate("(el) => { el.dataset.same = 'yes'; }")
        api.this_app["running"] = _files(55, 3)
        authed_page.clock.run_for(3_500)
        expect(card.locator(".nd-work")).to_have_text("Running 2 files.")
        expect(card.locator(".nd-run-pct")).to_have_text(["55%", "3%"])
        expect(link).to_have_attribute("data-same", "yes")

    def test_a_paused_node_still_finishing_shows_its_files(self, authed_page: Page, app_url: str) -> None:
        node = _node("n-1", "box", "disabled", enabled=False, running=_files(50))
        _open_nodes(authed_page, app_url, [node])

        card = authed_page.locator("#node-n-1")
        expect(card.locator(".nd-work")).to_have_text("Finishing 1 file.")
        expect(card.locator(".nd-dev h3")).to_have_text("CPU, 8 cores1 of 1 busy")
        expect(card.locator('[data-act="pause"]')).to_have_text("Resume")

    @pytest.mark.parametrize("state", ["ready", "offline", "update_needed", "disabled"])
    def test_every_card_can_be_paused_or_resumed_whatever_its_state(
        self, authed_page: Page, app_url: str, state: str
    ) -> None:
        paused = state == "disabled"
        api = _open_nodes(authed_page, app_url, [_node("n-1", "box", state, enabled=not paused)])
        word = "Resume" if paused else "Pause"
        button = authed_page.locator("#node-n-1").get_by_role("button", name=f"{word} box")
        expect(button).to_have_text(word)

        button.focus()
        authed_page.keyboard.press("Enter")

        other = authed_page.locator("#node-n-1").get_by_role("button", name=f"{'Pause' if paused else 'Resume'} box")
        expect(other).to_be_focused()
        assert api.bodies("PUT", "/nodes/n-1") == [{"enabled": paused}]

    def test_a_second_press_while_one_is_under_way_does_nothing(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, [_node("n-1", "box")])
        held = Held(authed_page, "PUT", "/nodes/n-1")
        button = _card_button(authed_page, "n-1", "pause")

        button.click()
        route = held.wait(authed_page)
        expect(button).to_have_attribute("aria-disabled", "true")
        assert route.request.post_data_json == {"enabled": False}
        button.click(force=True)
        _fulfill_json(route, {**api.nodes[0], "enabled": False})

        expect(button).to_have_text("Resume")
        assert not button.get_attribute("aria-disabled")
        # The held request was the only one: a second would have reached the canned API.
        assert api.bodies("PUT", "/nodes/n-1") == []

    @pytest.mark.parametrize(("enabled", "action"), [(True, "pause"), (False, "resume")])
    def test_a_failure_says_why(self, authed_page: Page, app_url: str, enabled: bool, action: str) -> None:
        api = _open_nodes(authed_page, app_url, [_node("n-1", "box", enabled=enabled)])
        api.failures["n-1"] = (500, {"error": "The disk is full"})

        _card_button(authed_page, "n-1", "pause").click()

        expect(authed_page.locator(".toast")).to_contain_text(f"Couldn't {action} box")
        expect(authed_page.locator(".toast")).to_contain_text("The disk is full")
        expect(_card_button(authed_page, "n-1", "pause")).to_have_text(action.title())

    @pytest.mark.parametrize(("running", "wait_ms"), [(True, 3_500), (False, 10_500)], ids=["running", "idle"])
    def test_the_list_is_read_sooner_while_files_run(
        self, authed_page: Page, app_url: str, running: bool, wait_ms: int
    ) -> None:
        authed_page.clock.install()
        api = _open_nodes(authed_page, app_url, [_node("n-1", "box", running=_files(10) if running else [])])
        expect(authed_page.locator("#node-n-1")).to_be_visible()
        reads = len(api.bodies("GET", "/nodes"))

        if not running:
            authed_page.clock.run_for(3_500)
            authed_page.evaluate("fetch('/api/nodes').then((r) => r.status)")
            # That one alone: a read the page had sent before it would have been counted by now.
            assert len(api.bodies("GET", "/nodes")) == reads + 1
        with authed_page.expect_request(lambda r: r.method == "GET" and r.url.endswith("/api/nodes"), timeout=5000):
            authed_page.clock.run_for(wait_ms if running else wait_ms - 3_500)

    def test_moving_percentages_leave_the_cards_buttons_in_place(self, authed_page: Page, app_url: str) -> None:
        authed_page.clock.install()
        node = _node("n-1", "box", url="", connects="node", last_called=None, running=_files(10))
        api = _open_nodes(authed_page, app_url, [node])
        button = _card_button(authed_page, "n-1", "pause")
        button.evaluate("(el) => { el.dataset.same = 'yes'; }")

        api.nodes[0]["running"] = _files(55)
        authed_page.clock.run_for(3_500)

        expect(authed_page.locator("#node-n-1 .nd-run-pct")).to_have_text("55%")
        expect(button).to_have_attribute("data-same", "yes")
